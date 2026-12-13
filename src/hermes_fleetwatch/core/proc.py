"""The single injectable subprocess / pid-probe seam (DESIGN §5.1, §5.7, §5.8).

Core is read-only: the only external commands fleetwatch ever runs are

* ``ps`` for the pid/environment scan (§5.7 signal 3),
* ``git worktree list --porcelain`` and ``git -C <repo> rev-parse HEAD`` (§5.8),
* ``sysctl -n hw.memsize`` for the host memory total on macOS (§5.6, M2b [OW]).

All go through :data:`RunFn`, a plain ``argv -> (returncode, stdout)`` callable that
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

from . import FleetwatchError

__all__ = [
    "ALLOWED_EXECUTABLES",
    "ALLOWED_GIT_SUBCOMMANDS",
    "ALLOWED_SYSCTL_KEYS",
    "DEFAULT_TIMEOUT_S",
    "PID_MAX",
    "RunFn",
    "check_argv",
    "pid_alive",
    "read_hw_memsize",
    "run_argv",
]

#: Liveness probes must never hang; every command is read-only and fast.
DEFAULT_TIMEOUT_S: Final = 5.0

#: Commands run under a C locale so their output is parseable regardless of the
#: operator's ``LANG``: ``ps -o lstart=`` prints ``Wed Dec  9 02:58:56 2026`` under
#: ``LC_ALL=C`` but month/day names (or ``12/ 9``) under other locales.
DETERMINISTIC_ENV: Final = {"LC_ALL": "C", "LANG": "C"}


def child_env() -> dict[str, str]:
    """Environment for every allowlisted probe: the parent environment plus the
    determinism overrides, with **all** ``GIT_*`` variables removed (FM-35 review F35-1).

    ``git`` prefers inherited ``GIT_DIR``/``GIT_WORK_TREE``/``GIT_INDEX_FILE`` over its
    ``-C`` argument, so a server started from inside a hook or a build shell would
    otherwise report an unrelated repository's HEAD as its own. FleetWatch pins every
    git probe with ``-C`` and has no use for GIT_* pass-through, so the scrub is safe
    for all callers, not just identity.
    """
    clean = {
        name: value for name, value in os.environ.items() if not name.upper().startswith("GIT_")
    }
    clean.update(DETERMINISTIC_ENV)
    return clean


#: Runtime allowlist (DESIGN §9.2 invariant 1). The AST test proves ``subprocess`` lives
#: only here; this tuple proves *what* may be spawned, evaluated on every call.
ALLOWED_EXECUTABLES: Final[frozenset[str]] = frozenset({"ps", "git", "sysctl"})

#: ``git`` may only run read-only plumbing: ``worktree list``, ``rev-parse`` and
#: ``status --porcelain`` (FM-35: the import-time dirty flag; ``status`` without
#: ``--porcelain`` stays refused, and ``status`` can never write).
ALLOWED_GIT_SUBCOMMANDS: Final[frozenset[tuple[str, ...]]] = frozenset(
    {("worktree", "list"), ("rev-parse",), ("status", "--porcelain")}
)

#: ``sysctl`` is read-only: only ``-n`` plus one of these host-memory keys (§5.6 M2b).
#: The AST sweep confines the literal ``sysctl`` to this module.
ALLOWED_SYSCTL_KEYS: Final[frozenset[str]] = frozenset({"hw.memsize"})

#: ``pid_t`` upper bound is platform specific; reject obvious garbage early.
PID_MAX: Final = 2**31 - 1

#: The injectable seam: ``run(argv) -> (returncode, stdout)``.
RunFn = Callable[[Sequence[str]], "tuple[int, str]"]


def _git_subcommand(args: Sequence[str]) -> tuple[str, ...]:
    """The first non-option token(s) of a ``git`` invocation, skipping ``-C <path>``."""
    index = 0
    while index < len(args):
        token = args[index]
        if token == "-C":
            index += 2
            continue
        if token.startswith("-"):
            index += 1
            continue
        return tuple(args[index : index + 2])
    return ()


def check_argv(argv: Sequence[str]) -> None:
    """Refuse anything outside the read-only allowlist, *before* spawning it.

    Raises :class:`FleetwatchError` so a caller bug can never turn into an arbitrary
    subprocess; the AST sweep in ``tests/test_readonly_invariants.py`` is the static
    half of the same invariant.
    """
    if not argv:
        raise FleetwatchError("refusing to run an empty argv")
    program = str(argv[0])
    if program not in ALLOWED_EXECUTABLES:
        raise FleetwatchError(
            f"refusing to run {program!r}; fleetwatch may only run {sorted(ALLOWED_EXECUTABLES)}"
        )
    if program == "git":
        sub = _git_subcommand([str(token) for token in argv[1:]])
        if not any(sub[: len(allowed)] == allowed for allowed in ALLOWED_GIT_SUBCOMMANDS):
            raise FleetwatchError(
                f"refusing to run git {' '.join(sub)!r}; allowed: "
                + ", ".join(" ".join(pair) for pair in sorted(ALLOWED_GIT_SUBCOMMANDS))
            )
    if program == "sysctl":
        tokens = [str(token) for token in argv[1:]]
        if len(tokens) != 2 or tokens[0] != "-n" or tokens[1] not in ALLOWED_SYSCTL_KEYS:
            raise FleetwatchError(
                f"refusing to run sysctl {tokens!r}; only '-n' with one read-only key "
                f"from {sorted(ALLOWED_SYSCTL_KEYS)} is allowed"
            )


def run_argv(argv: Sequence[str], *, timeout_s: float = DEFAULT_TIMEOUT_S) -> tuple[int, str]:
    """Run an allowlisted read-only command and return ``(returncode, stdout)``.

    Raises :class:`FleetwatchError` for a command outside :func:`check_argv` (that is a
    programming error, never a runtime condition). A missing binary, timeout or OS error
    on an allowed command becomes ``(127, "")`` so the caller can emit an envelope
    instead of crashing a poll.
    """
    check_argv(argv)
    try:
        completed = subprocess.run(
            list(argv),
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
            env=child_env(),
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return 127, ""
    return completed.returncode, completed.stdout or ""


def read_hw_memsize(run: RunFn = run_argv) -> int | None:
    """Host RAM in bytes via the read-only ``sysctl -n hw.memsize`` probe (macOS).

    Returns ``None`` when the binary is absent (``run_argv`` maps ``OSError`` to
    ``(127, "")``), the key is unavailable, or the output is not a positive integer.
    Callers degrade the *host-total* channel to ``unknown`` rather than failing the
    memory envelope (DESIGN §7 invariant 1: absent ⇒ skip, never fail).
    """
    returncode, output = run(["sysctl", "-n", "hw.memsize"])
    if returncode != 0:
        return None
    try:
        total = int(output.strip())
    except (TypeError, ValueError):
        return None
    return total if total > 0 else None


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
