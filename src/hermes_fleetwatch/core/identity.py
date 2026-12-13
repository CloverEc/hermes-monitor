"""FleetWatch's own build identity, captured once when this module is imported (FM-35).

This is deliberately a *separate* concept from the Hermes gateway version/commit that
``fleet_status``/``fleet_snapshot`` report from ``gateway_state.json``: those fields describe
the gateway being monitored, while this module describes the monitor process that is running.
Keeping them apart means a drifting gateway and a drifted monitor cannot be mistaken for each
other — one is fleet data, the other is the observer's own identity.

Fail-safe rules (owner acceptance criteria):

* every value that cannot be observed is ``None`` (or the closed kind ``"unknown"``) plus a
  short, **path-free** reason — never a guess;
* the build commit is read exactly once, at import, from the git tree the running package
  actually lives in (``git -C <package dir> …``), so a ``git checkout`` after start-up never
  changes the running server's answer, and a non-git tree (wheel, frozen bundle) reports
  ``commit_sha: null`` instead of a plausible-but-wrong SHA;
* no absolute path, user name, profile/board name or credential is ever emitted.

The import-time capture is the reason this lives in its own module: importing
:mod:`hermes_fleetwatch.mcp_server.tools` (one per server process) imports this module once,
so both transports observe the same snapshot for the lifetime of the process.
"""

from __future__ import annotations

import importlib.metadata
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from .proc import RunFn, run_argv

__all__ = [
    "BuildIdentity",
    "capture_build",
    "capture_version",
    "identity",
    "started_at_iso",
]

#: Distribution name as installed by ``pyproject.toml``.
_DISTRIBUTION: Final = "hermes-fleetwatch"

#: The package directory itself; git resolves the tree it lives in from here.
_PACKAGE_DIR: Final = Path(__file__).resolve().parent.parent

#: Full (optionally SHA-256) object name — anything else is not a commit we will publish.
_HEX_SHA: Final = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")

#: Process import instant (epoch seconds), not the time of any particular call.
_STARTED_AT_EPOCH: Final[int] = int(time.time())


@dataclass(frozen=True)
class BuildIdentity:
    """One immutable snapshot of how the running package got here."""

    version: str | None
    version_source: str | None
    build_kind: str
    commit_sha: str | None
    dirty: bool | None
    reason: str
    started_at_epoch: int


def capture_version() -> tuple[str | None, str | None, str]:
    """Installed distribution version, else the static ``__version__``, else ``None`` + reason.

    ``importlib.metadata`` reads the *imported* distribution (an editable install included) and
    makes no network call. Only when the package is not installed at all does the static
    attribute stand in; the returned source says which one answered.
    """
    try:
        return importlib.metadata.version(_DISTRIBUTION), "metadata", ""
    except importlib.metadata.PackageNotFoundError:
        pass
    except Exception:  # noqa: BLE001 - corrupt metadata must degrade, not crash the server
        pass
    import hermes_fleetwatch as package  # local import: the parent is already initialised

    static = getattr(package, "__version__", None)
    if isinstance(static, str) and static.strip():
        return static.strip(), "static", ""
    return None, None, "neither distribution metadata nor a static version is available"


def _installed_kind(package_dir: Path) -> str:
    """``"wheel"`` only when the imported package resolves to an installed ``site-packages`` dir."""
    try:
        dist = importlib.metadata.distribution(_DISTRIBUTION)
        located = Path(str(dist.locate_file("hermes_fleetwatch"))).resolve()
        if located != package_dir.resolve():
            return "unknown"
        parts = {part.lower() for part in located.parts}
    except Exception:  # noqa: BLE001 - absent/broken metadata is just "unknown"
        return "unknown"
    if "site-packages" in parts or "dist-packages" in parts:
        return "wheel"
    return "unknown"


def capture_build(
    run: RunFn = run_argv,
    *,
    frozen: bool | None = None,
    package_dir: Path | None = None,
) -> tuple[str, str | None, bool | None, str]:
    """Classify the build and capture its commit exactly once.

    Returns ``(kind, commit_sha, dirty, reason)``. ``kind`` is one of ``git``/``wheel``/
    ``frozen``/``unknown``. A git tree whose HEAD does not resolve yet (a fresh ``git init``)
    is still ``git`` with ``commit_sha: None``: there is no commit to report, and inventing
    one would be the failure mode this function exists to avoid.
    """
    if frozen is None:
        frozen = bool(getattr(sys, "_MEIPASS", None) or getattr(sys, "frozen", False))
    if frozen:
        return "frozen", None, None, "frozen bundle: no git metadata to read"

    root = package_dir if package_dir is not None else _PACKAGE_DIR
    if _installed_kind(root) == "wheel":
        # A wheel-installed package is a wheel build even when the venv happens to sit inside
        # some unrelated git checkout: reporting that checkout's HEAD would be a plausible but
        # wrong SHA, which is worse than reporting none.
        return "wheel", None, None, "installed distribution: no git metadata"
    returncode, toplevel = run(["git", "-C", str(root), "rev-parse", "--show-toplevel"])
    if returncode != 0 or not toplevel.strip():
        return "unknown", None, None, "no git metadata and not a recognised installation"

    returncode, head = run(["git", "-C", str(root), "rev-parse", "HEAD"])
    commit = head.strip()
    if returncode != 0 or not _HEX_SHA.match(commit):
        return "git", None, None, "git checkout without a commit yet (unborn HEAD)"

    returncode, status = run(["git", "-C", str(root), "status", "--porcelain"])
    if returncode != 0:
        return "git", commit, None, "commit captured at import; working-tree state unreadable"
    return "git", commit, bool(status.strip()), "commit captured at import from the checkout"


def started_at_iso(epoch: int) -> str:
    """UTC ISO-8601 with a trailing ``Z`` and second precision (deterministic, locale-free)."""
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))


def _capture() -> BuildIdentity:
    version, version_source, version_reason = capture_version()
    kind, commit, dirty, reason = capture_build()
    if version_reason:
        reason = f"{reason}; {version_reason}" if reason else version_reason
    return BuildIdentity(
        version=version,
        version_source=version_source,
        build_kind=kind,
        commit_sha=commit,
        dirty=dirty,
        reason=reason,
        started_at_epoch=_STARTED_AT_EPOCH,
    )


_CAPTURED: Final[BuildIdentity] = _capture()


def identity() -> BuildIdentity:
    """The snapshot taken when this module was first imported (never recomputed)."""
    return _CAPTURED
