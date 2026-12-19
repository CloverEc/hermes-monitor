"""Per-profile inventory (DESIGN §5.2) — raw facts, never an ``auth.json`` read.

For every ``<home>/profiles/<name>/`` that is not a ``*.deleted`` tombstone this module
reports presence and freshness of the sources a profile verdict is allowed to use:

* ``runtime/active_sessions.json`` (authoritative busy/idle),
* the newest file under ``logs/`` (ERROR-rate evidence),
* ``state.db`` readability via the §3.4 tier ladder,
* cron ticker marker presence (§5.5).

The only verdict-shaped field is ``activity`` = ``busy`` / ``idle`` / ``unknown``,
derived from ``active_sessions.json`` alone. Credential health is *not* judged here.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, Final

from . import envelope
from .config import Config
from .profile_scope import ProfileGate
from .sqlite_ro import read_db

__all__ = ["CRON_MARKERS", "collect_profiles"]

CRON_MARKERS: Final[tuple[str, ...]] = (
    "jobs.json",
    "ticker_heartbeat",
    "ticker_last_success",
    "executions.db",
    ".tick.lock",
    ".jobs.lock",
)


def collect_profiles(
    home: str | Path,
    cfg: Config,
    *,
    now: int | None = None,
    tmp_root: str | Path | None = None,
    copy_small_max_bytes: int | None = None,
    gate: ProfileGate | None = None,
) -> dict[str, dict[str, Any]]:
    """Return one ``profiles`` envelope with a fact row per non-tombstone profile.

    ``gate`` is the ``sessions.allow_profiles`` scope.  A profile outside it is not
    enumerated, not stat-ed and not opened: the row set *is* the allowlisted set, so a
    forbidden profile cannot be inferred from a name, a count or an absent-entry list.
    """
    read_at = int(time.time()) if now is None else int(now)
    gate = ProfileGate.from_config(cfg) if gate is None else gate
    root = Path(home)
    profiles_dir = root / "profiles"
    if not profiles_dir.exists():
        return {
            "profiles": envelope(
                "profiles.status",
                value={"profiles": [], "count": 0, "profiles_dir": str(profiles_dir)},
                state="empty",
                source=str(profiles_dir),
                reason="profiles directory absent",
                read_at=read_at,
            )
        }
    try:
        entries = sorted(profiles_dir.iterdir(), key=lambda item: item.name)
    except OSError as exc:
        return {
            "profiles": envelope(
                "profiles.status",
                value=None,
                state="unreachable",
                source=str(profiles_dir),
                reason=f"profiles directory unreadable: {exc}",
                code="E_AUTH_DENIED" if isinstance(exc, PermissionError) else "E_PARSE",
                read_at=read_at,
            )
        }

    rows: list[dict[str, Any]] = []
    for entry in entries:
        if not entry.is_dir() or entry.name.endswith(".deleted"):
            continue
        if not gate.allows(entry.name):
            # Gate BEFORE the row is built: no stat, no state.db open, no log listing.
            continue
        rows.append(
            _profile_row(
                entry,
                read_at=read_at,
                tmp_root=tmp_root,
                copy_small_max_bytes=copy_small_max_bytes,
            )
        )

    # DESIGN §3.2 optional-artifact rule (M1d F2): a profile may never have used a
    # state.db; that is a skippable absence, not an unreadable input.
    absent = [row["name"] for row in rows if not row["state_db"]["exists"]]
    value = {
        "profiles": rows,
        "count": len(rows),
        "profiles_dir": str(profiles_dir),
        "absent": absent,
    }
    if not rows:
        return {
            "profiles": envelope(
                "profiles.status",
                value=value,
                state="empty",
                source=str(profiles_dir),
                reason="zero non-tombstone profiles",
                read_at=read_at,
            )
        }
    skipped = ", ".join(absent)
    return {
        "profiles": envelope(
            "profiles.status",
            value=value,
            state="ok",
            source=str(profiles_dir),
            reason=f"state.db absent (optional) for: {skipped}" if skipped else "",
            read_at=read_at,
        )
    }


def session_activity(home: str | Path, profile: str, *, read_at: int) -> dict[str, Any]:
    """Active-session row for one profile, including the home-level ``default``.

    ``profiles.status`` covers only ``profiles/*``; the root profile has the same file at
    ``<home>/runtime/active_sessions.json``. M3.1b needs one uniform projection for both.
    """
    base = Path(home) if profile in ("default", "", None) else Path(home) / "profiles" / profile
    return _active_sessions(base / "runtime" / "active_sessions.json", read_at)


def _profile_row(
    profile_dir: Path,
    *,
    read_at: int,
    tmp_root: str | Path | None,
    copy_small_max_bytes: int | None,
) -> dict[str, Any]:
    sessions = _active_sessions(profile_dir / "runtime" / "active_sessions.json", read_at)
    logs = _logs_freshness(profile_dir / "logs", read_at)
    state_db = _state_db(profile_dir / "state.db", tmp_root, copy_small_max_bytes)
    cron = _cron_presence(profile_dir / "cron", read_at)
    activity = sessions["activity"]
    return {
        "name": profile_dir.name,
        "path": str(profile_dir),
        "active_sessions": sessions,
        "activity": activity,
        "logs": logs,
        "state_db": state_db,
        "cron": cron,
        # Explicitly redundant, so consumers can key on one documented field.
        "profile_verdict": {"activity": activity, "basis": "runtime/active_sessions.json"},
    }


def _active_sessions(path: Path, read_at: int) -> dict[str, Any]:
    row: dict[str, Any] = {
        "path": str(path),
        "exists": path.is_file(),
        "age_s": None,
        "session_count": None,
        "session_ids": None,
        "activity": "unknown",
        "error": None,
    }
    if not path.is_file():
        return row
    row["age_s"] = _file_age(path, read_at)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        row["error"] = f"unparseable: {exc}"
        return row
    count = _session_count(data)
    if count is None:
        row["error"] = f"unexpected active_sessions shape: {type(data).__name__}"
        return row
    row["session_count"] = count
    row["session_ids"] = _session_ids(data)
    row["activity"] = "busy" if count > 0 else "idle"
    return row


#: DESIGN §5.4: how many active session ids are echoed; enough to judge one goal.
_MAX_SESSION_IDS: Final = 50


def _session_ids(data: Any) -> list[str]:
    """Return the active session ids (bounded), or ``[]`` when the shape carries none."""

    raw: Any
    if isinstance(data, list):
        raw = data
    elif isinstance(data, dict):
        raw = data.get("sessions")
        if isinstance(raw, dict):
            raw = list(raw.values())
        elif raw is None and "session_id" in data:
            raw = [data]
    else:
        return []
    if not isinstance(raw, list):
        return []
    ids: list[str] = []
    for item in raw[:_MAX_SESSION_IDS]:
        if isinstance(item, str):
            ids.append(item)
        elif isinstance(item, dict):
            value = item.get("session_id") or item.get("id")
            if isinstance(value, str):
                ids.append(value)
    return ids


def _session_count(data: Any) -> int | None:
    if isinstance(data, list):
        return len(data)
    if isinstance(data, dict):
        sessions = data.get("sessions")
        if isinstance(sessions, list):
            return len(sessions)
        if isinstance(sessions, dict):
            return len(sessions)
        if "session_id" in data:
            return 1
        return 0
    return None


def _logs_freshness(logs_dir: Path, read_at: int) -> dict[str, Any]:
    row: dict[str, Any] = {
        "path": str(logs_dir),
        "exists": logs_dir.is_dir(),
        "files": [],
        "newest_age_s": None,
        "error": None,
    }
    if not logs_dir.is_dir():
        return row
    try:
        entries = sorted(logs_dir.iterdir(), key=lambda item: item.name)
    except OSError as exc:
        row["error"] = f"unreadable: {exc}"
        return row
    files: list[dict[str, Any]] = []
    for entry in entries:
        try:
            stat = entry.stat()
        except OSError:
            continue
        if not entry.is_file():
            continue
        files.append(
            {
                "name": entry.name,
                "size": stat.st_size,
                "age_s": max(0, read_at - int(stat.st_mtime)),
            }
        )
    row["files"] = files
    if files:
        row["newest_age_s"] = min(item["age_s"] for item in files)
    return row


def _state_db(
    path: Path,
    tmp_root: str | Path | None,
    copy_small_max_bytes: int | None,
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "path": str(path),
        "exists": path.is_file(),
        "size": None,
        "tier": None,
        "readable": False,
        "code": None,
        "reason": None,
    }
    if not path.is_file():
        row["reason"] = "state.db absent"
        return row
    try:
        row["size"] = os.stat(path).st_size
    except OSError:
        pass
    if tmp_root is None:
        row["reason"] = "no tmp_root supplied for SQLite tiers"
        return row
    kwargs: dict[str, Any] = {"tmp_root": tmp_root}
    if copy_small_max_bytes is not None:
        kwargs["copy_small_max_bytes"] = copy_small_max_bytes
    with read_db(path, **kwargs) as db:
        row["tier"] = db.tier
        row["readable"] = db.ok
        row["code"] = db.code
        row["reason"] = db.reason
    return row


def _cron_presence(cron_dir: Path, read_at: int) -> dict[str, Any]:
    row: dict[str, Any] = {
        "path": str(cron_dir),
        "exists": cron_dir.is_dir(),
        "markers": {},
    }
    markers: dict[str, Any] = {}
    for name in CRON_MARKERS:
        marker = cron_dir / name
        entry: dict[str, Any] = {"exists": marker.exists()}
        if marker.exists():
            try:
                stat = marker.stat()
                entry["size"] = stat.st_size
                entry["age_s"] = max(0, read_at - int(stat.st_mtime))
            except OSError:
                entry["exists"] = False
        markers[name] = entry
    row["markers"] = markers
    return row


def _file_age(path: Path, read_at: int) -> int:
    try:
        return max(0, read_at - int(os.stat(path).st_mtime))
    except OSError:
        return 0
