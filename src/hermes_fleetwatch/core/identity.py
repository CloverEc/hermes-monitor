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
  actually lives in (``git -C <package dir> …``, with every inherited ``GIT_*`` variable
  scrubbed because git would otherwise prefer an ambient ``GIT_DIR`` over ``-C``), so a
  ``git checkout`` after start-up never changes the running server's answer, and any
  non-checkout build (wheel, site-packages copy, frozen bundle) reports ``commit_sha:
  null`` — classified from its own location, never from a repository merely surrounding
  it — instead of a plausible-but-wrong SHA;
* no absolute path, user name, profile/board name or credential is ever emitted.

The import-time capture is the reason this lives in its own module: importing
:mod:`hermes_fleetwatch.mcp_server.tools` (one per server process) imports this module once,
so both transports observe the same snapshot for the lifetime of the process.
"""

from __future__ import annotations

import importlib.metadata
import json
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final
from urllib.parse import urlparse
from urllib.request import url2pathname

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


def _file_url_root(url: str) -> Path | None:
    """Decode a ``file:`` URL to a resolved path, or ``None`` for any other scheme."""
    try:
        parsed = urlparse(url)
        if parsed.scheme != "file":
            return None
        return Path(url2pathname(parsed.path)).resolve()
    except Exception:  # noqa: BLE001 - an undecodable URL vouches for nothing
        return None


def _dist_describes(dist: Any, loaded_dir: Path) -> bool:
    """Whether one distribution's metadata covers the package directory that was loaded.

    PEP 610 writes ``direct_url.json`` for *every* direct-origin install — ``archive_info``
    (a local wheel file), plain ``dir_info`` (a local directory), ``vcs_info`` — not only
    PEP 660 editables. Only ``dir_info.editable`` may vouch through the recorded root (an
    ancestor check); everything else is decided by the layout test alone, with the URL
    percent-decoded (review round 2, P1/P2).
    """
    try:
        raw = dist.read_text("direct_url.json")
    except Exception:  # noqa: BLE001 - unreadable sidecar: fall back to the layout test
        raw = None
    if raw:
        try:
            info = json.loads(raw)
        except Exception:  # noqa: BLE001 - malformed sidecar cannot vouch for anything either
            info = None
        if isinstance(info, dict):
            dir_info = info.get("dir_info")
            if isinstance(dir_info, dict) and dir_info.get("editable") is True:
                root = _file_url_root(str(info.get("url", "")))
                if root is not None:
                    # An editable checkout vouches for trees under its own root — and for
                    # nothing outside it, wherever they live.
                    try:
                        loaded_dir.relative_to(root)
                    except ValueError:
                        return False
                    return True
    try:
        return Path(str(dist.locate_file("hermes_fleetwatch"))).resolve() == loaded_dir
    except Exception:  # noqa: BLE001 - broken metadata cannot vouch for anything
        return False


def _metadata_describes(loaded_dir: Path) -> bool:
    """Whether the installed ``hermes-fleetwatch`` metadata covers ``loaded_dir``.

    A wheel lays the package out directly under the dist-info location; an editable
    install (PEP 660) points at a project root that must be an ancestor of the loaded
    package. Anything else — a ``PYTHONPATH`` shadow, a copied tree — is a different
    copy (review F35-3).
    """
    try:
        dist = importlib.metadata.distribution(_DISTRIBUTION)
    except Exception:  # noqa: BLE001 - absent metadata simply means "not described"
        return False
    return _dist_describes(dist, loaded_dir)


def capture_version() -> tuple[str | None, str | None, str]:
    """Version of the package this process *loaded* (review F35-3).

    ``importlib.metadata`` answers for the first distribution matching the name, not
    necessarily the copy that was imported: a ``PYTHONPATH`` shadow or a copied tree
    can pair with metadata from an unrelated install. Metadata is therefore trusted
    only when it describes the loaded package (wheel layout, or an editable root above
    it); otherwise the loaded module's own static ``__version__`` stands in, with a
    short path-free reason. On genuine installs the two agree, so the common source
    stays ``metadata``; no network call is ever made.
    """
    import hermes_fleetwatch as package  # local import: the parent is already initialised

    loaded_dir = Path(str(getattr(package, "__file__", ""))).resolve().parent
    raw_static = getattr(package, "__version__", None)
    static = raw_static.strip() if isinstance(raw_static, str) and raw_static.strip() else None
    meta: str | None = None
    try:
        raw_meta = importlib.metadata.version(_DISTRIBUTION)
        meta = raw_meta.strip() if isinstance(raw_meta, str) and raw_meta.strip() else None
    except importlib.metadata.PackageNotFoundError:
        pass
    except Exception:  # noqa: BLE001 - corrupt metadata must degrade, not crash the server
        pass
    if meta is not None and _metadata_describes(loaded_dir):
        if static is not None and static != meta:
            return (
                meta,
                "metadata",
                "distribution metadata disagrees with the loaded package's static version",
            )
        return meta, "metadata", ""
    if static is not None:
        if meta is not None:
            return (
                static,
                "static",
                "installed metadata describes a different copy than the loaded package",
            )
        return static, "static", ""
    if meta is not None:
        # Metadata exists but does not describe the loaded copy, and the copy carries no
        # static version: honest null beats a version belonging to some other install.
        return None, None, "installed metadata describes a different copy than the loaded package"
    return None, None, "neither distribution metadata nor a static version is available"


def _installed_kind(package_dir: Path) -> str:
    """Classify from *where the package was imported from*, before consulting any repo.

    ``"wheel"`` when metadata lands on this very directory under a site-packages layout;
    ``"installed"`` for a copy under a site-packages/dists-packages directory whose
    metadata is absent or points elsewhere (a hand-copied tree is still an installed
    layout, and the enclosing repository — if any — says nothing about it); ``""`` when
    this is not an installed layout at all, the only case where a git probe legitimately
    describes the running code (review F35-2).
    """
    resolved = package_dir.resolve()
    parts = {part.lower() for part in resolved.parts}
    if "site-packages" not in parts and "dist-packages" not in parts:
        return ""
    return "wheel" if _metadata_describes(resolved) else "installed"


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
    installed = _installed_kind(root)
    if installed == "wheel":
        # A wheel-installed package is a wheel build even when the venv happens to sit inside
        # some unrelated git checkout: reporting that checkout's HEAD would be a plausible but
        # wrong SHA, which is worse than reporting none.
        return "wheel", None, None, "installed distribution: no git metadata"
    if installed == "installed":
        # A copy under a site-packages layout without matching metadata (review F35-2): an
        # enclosing repository — typically a venv's parent project — describes neither the
        # copy nor its provenance, so git is not consulted at all.
        return (
            "unknown",
            None,
            None,
            "package found in an installed layout without matching metadata: "
            "no surrounding git tree was consulted",
        )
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
