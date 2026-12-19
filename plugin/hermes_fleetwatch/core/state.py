"""Goal / loop / cron state collection (DESIGN §5.4, §5.5) — data, not rules.

Goal and loop state live in ``state_meta`` of **each** profile ``state.db`` (plus the root
``state.db``). This module walks every database through the §3.4 tier ladder and turns
``goal:%`` / ``loop:%`` rows into :class:`GoalSignals` / :class:`LoopSignals`. Missing
keys are tolerated because Hermes adds fields over time; nothing is inferred as "stalled"
or "expired" here — M2 owns every threshold and verdict.

Cron collection reports, per profile: ``jobs.json`` shape, ``ticker_heartbeat`` and
``ticker_last_success`` (mtime *and* content), ``executions`` status counts via
``sqlite_ro``, and lock-file age. Locks are never acquired; a lock's existence is only
stat-ed.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Final

from . import envelope
from .config import Config
from .gateway import parse_timestamp
from .proc import pid_alive as default_pid_alive
from .profile_scope import DEFAULT_PROFILE, ProfileGate
from .redact import redact_text
from .sqlite_ro import read_db, table_has

# DESIGN §5.5 [RV-M2 M2-M7], source-verified upstream ``cron/jobs.py``
# (``_acquire_flock`` + ``_JOBS_LOCK_TIMEOUT_SECONDS``): ``.jobs.lock`` is a
# persistent flock anchor and this 30.0 s is the **acquisition wait bound**, not a
# hold TTL — its mtime never refreshes while the lock is held. Never derive a
# firing signal from lock-file age.
JOBS_LOCK_ACQUIRE_TIMEOUT_S: Final = 30.0
_MAX_JOB_ROWS: Final = 200

__all__ = [
    "JOBS_LOCK_ACQUIRE_TIMEOUT_S",
    "CRON_STATUSES",
    "GoaloopFiles",
    "GoalSignals",
    "LoopSignals",
    "collect_cron",
    "collect_state",
    "parse_goal_row",
    "parse_loop_row",
]

CRON_STATUSES: Final[tuple[str, ...]] = (
    "claimed",
    "running",
    "completed",
    "failed",
    "unknown",
    "cancelled",
    "missed",
)

_TIER4_NOTE: Final = "DESIGN §3.4 tier 4 (large state.db without -shm; never copied)"


@dataclass(frozen=True)
class GoalSignals:
    """Raw fields of one ``goal:<session_id>`` state_meta row."""

    key: str
    session_id: str
    profile: str | None = None
    status: str | None = None
    turns_used: int | None = None
    max_turns: int | None = None
    last_turn_at: float | None = None
    last_verdict: str | None = None
    paused_reason: str | None = None
    waiting_on_pid: int | None = None
    waiting_until: float | None = None
    waiting_since: float | None = None
    waiting_reason: str | None = None
    consecutive_parse_failures: int | None = None
    consecutive_transport_failures: int | None = None
    last_turn_age_s: int | None = None
    waiting_until_age_s: int | None = None
    parse_error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class LoopSignals:
    """Raw fields of one ``loop:<sid>`` state_meta row (feature-detected)."""

    key: str
    session_id: str
    profile: str | None = None
    status: str | None = None
    next_due_at: float | None = None
    max_ticks: int | None = None
    ticks_used: int | None = None
    last_tick_at: float | None = None
    next_due_age_s: int | None = None
    parse_error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class GoaloopFiles:
    """Per-database read outcome shared by the goal and loop aggregates."""

    files: list[dict[str, Any]]


def collect_state(
    home: str | Path,
    cfg: Config,
    *,
    now: int | None = None,
    tmp_root: str | Path | None = None,
    copy_small_max_bytes: int | None = None,
    gate: ProfileGate | None = None,
) -> dict[str, dict[str, Any]]:
    """Return ``goals``, ``loops`` and ``cron`` envelopes for one home.

    ``gate`` (``sessions.allow_profiles``) is applied before any profile ``state.db`` or
    ``cron/`` directory is enumerated: a hidden profile contributes no goal, loop, cron
    row, no ``profiles_scanned``/``absent`` entry and no file source line.

    The host-level rows Hermes writes at ``<home>/state.db`` and ``<home>/cron/`` carry no
    profile column, but they are the **default profile's** data.  They are therefore part
    of the allowlist too: they are read only when ``sessions.allow_profiles`` lists the
    literal name :data:`~hermes_fleetwatch.core.profile_scope.DEFAULT_PROFILE`
    (``"default"``).  Otherwise no root database is opened at all, so its session ids,
    goal keys, cron job ids and the ``<root>`` attribution cannot appear in any envelope
    or finding subject.  Pure host metrics (uptime, disk, gateway process liveness) are a
    separate scope and keep working — they never carry per-profile rows.
    """
    read_at = int(time.time()) if now is None else int(now)
    gate = ProfileGate.from_config(cfg) if gate is None else gate
    root = Path(home)

    goals: list[dict[str, Any]] = []
    loops: list[dict[str, Any]] = []
    files: list[dict[str, Any]] = []
    db_paths: list[tuple[str | None, Path]] = []
    if gate.allows(DEFAULT_PROFILE):
        db_paths.append((None, root / "state.db"))
    db_paths.extend((profile.name, profile / "state.db") for profile in _profile_dirs(root, gate))

    for profile, path in db_paths:
        file_row, goal_rows, loop_rows = _read_state_db(
            path,
            profile=profile,
            read_at=read_at,
            tmp_root=tmp_root,
            copy_small_max_bytes=copy_small_max_bytes,
        )
        files.append(file_row)
        goals.extend(goal_rows)
        loops.extend(loop_rows)

    return {
        "goals": _aggregate(
            "state.goals",
            rows=goals,
            files=files,
            noun="goal",
            empty_reason="zero goal:* rows in readable state_meta tables",
            read_at=read_at,
        ),
        "loops": _aggregate(
            "state.loops",
            rows=loops,
            files=files,
            noun="loop",
            empty_reason="zero loop:* rows in readable state_meta tables",
            read_at=read_at,
        ),
        "cron": collect_cron(
            root,
            cfg,
            now=read_at,
            tmp_root=tmp_root,
            copy_small_max_bytes=copy_small_max_bytes,
            gate=gate,
        ),
    }


def _read_state_db(
    path: Path,
    *,
    profile: str | None,
    read_at: int,
    tmp_root: str | Path | None,
    copy_small_max_bytes: int | None,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    row: dict[str, Any] = {
        "profile": profile,
        "path": str(path),
        "exists": path.is_file(),
        "size": None,
        "tier": None,
        "readable": False,
        "code": None,
        "reason": None,
        "goals": 0,
        "loops": 0,
    }
    if not path.is_file():
        row["reason"] = "state.db absent"
        return row, [], []
    try:
        row["size"] = os.stat(path).st_size
    except OSError:
        pass
    if tmp_root is None:
        row["reason"] = "no tmp_root supplied for SQLite tiers"
        row["code"] = "E_PARSE"
        return row, [], []

    kwargs: dict[str, Any] = {"tmp_root": tmp_root}
    if copy_small_max_bytes is not None:
        kwargs["copy_small_max_bytes"] = copy_small_max_bytes
    with read_db(path, **kwargs) as db:
        row["tier"] = db.tier
        row["readable"] = db.ok
        row["code"] = db.code
        row["reason"] = db.reason
        if not db.ok or db.conn is None:
            if db.tier == "unreachable":
                row["reason"] = f"{db.reason}; {_TIER4_NOTE}"
            return row, [], []
        if not table_has(db.conn, "state_meta"):
            row["code"] = "E_SCHEMA_MISMATCH"
            row["reason"] = "state_meta table absent (feature-detected)"
            return row, [], []
        try:
            raw_rows = db.conn.execute(
                "SELECT key, value FROM state_meta "
                "WHERE key LIKE 'goal:%' OR key LIKE 'loop:%' ORDER BY key"
            ).fetchall()
        except sqlite3.Error as exc:
            row["code"] = "E_PARSE"
            row["reason"] = f"state_meta query failed: {exc}"
            return row, [], []

    goals: list[dict[str, Any]] = []
    loops: list[dict[str, Any]] = []
    for key, value in raw_rows:
        key_text = str(key)
        if key_text.startswith("goal:"):
            goals.append(
                parse_goal_row(key_text, value, profile=profile, read_at=read_at).to_dict()
            )
        elif key_text.startswith("loop:"):
            loops.append(
                parse_loop_row(key_text, value, profile=profile, read_at=read_at).to_dict()
            )
    row["goals"] = len(goals)
    row["loops"] = len(loops)
    return row, goals, loops


def parse_goal_row(key: str, raw: Any, *, profile: str | None, read_at: int) -> GoalSignals:
    """Parse one ``goal:<sid>`` value, tolerating missing keys and bad JSON."""
    session_id = key.partition(":")[2]
    data, err = _decode_state_json(raw)
    if data is None:
        return GoalSignals(key=key, session_id=session_id, profile=profile, parse_error=err)
    last_turn = parse_timestamp(data.get("last_turn_at"))
    waiting_until = parse_timestamp(data.get("waiting_until"))
    waiting_since = parse_timestamp(data.get("waiting_since"))
    reason = data.get("waiting_reason") or data.get("paused_reason")
    return GoalSignals(
        key=key,
        session_id=session_id,
        profile=profile,
        status=_opt_str(data.get("status")),
        turns_used=_opt_int(data.get("turns_used")),
        max_turns=_opt_int(data.get("max_turns")),
        last_turn_at=last_turn,
        last_verdict=_opt_str(data.get("last_verdict")),
        paused_reason=_opt_str(data.get("paused_reason")),
        waiting_on_pid=_opt_int(data.get("waiting_on_pid")),
        waiting_until=waiting_until,
        waiting_since=waiting_since,
        waiting_reason=redact_text(reason) if isinstance(reason, str) else None,
        consecutive_parse_failures=_opt_int(data.get("consecutive_parse_failures")),
        consecutive_transport_failures=_opt_int(data.get("consecutive_transport_failures")),
        last_turn_age_s=_age(last_turn, read_at),
        waiting_until_age_s=_age(waiting_until, read_at),
    )


def parse_loop_row(key: str, raw: Any, *, profile: str | None, read_at: int) -> LoopSignals:
    """Parse one ``loop:<sid>`` value, tolerating missing keys and bad JSON."""
    session_id = key.partition(":")[2]
    data, err = _decode_state_json(raw)
    if data is None:
        return LoopSignals(key=key, session_id=session_id, profile=profile, parse_error=err)
    next_due = parse_timestamp(data.get("next_due_at"))
    return LoopSignals(
        key=key,
        session_id=session_id,
        profile=profile,
        status=_opt_str(data.get("status")),
        next_due_at=next_due,
        max_ticks=_opt_int(data.get("max_ticks")),
        ticks_used=_opt_int(data.get("ticks_used") or data.get("ticks")),
        last_tick_at=parse_timestamp(data.get("last_tick_at")),
        next_due_age_s=_age(next_due, read_at),
    )


def collect_cron(
    home: str | Path,
    cfg: Config,
    *,
    now: int | None = None,
    tmp_root: str | Path | None = None,
    copy_small_max_bytes: int | None = None,
    pid_alive: Any = default_pid_alive,
    gate: ProfileGate | None = None,
) -> dict[str, Any]:
    """Return the ``cron`` envelope for the root home and every allowlisted profile.

    The root ``<home>/cron/`` directory is the **default profile's** cron store: it is
    read only when ``sessions.allow_profiles`` lists ``"default"`` (see
    :data:`~hermes_fleetwatch.core.profile_scope.DEFAULT_PROFILE`).  Denied, it
    contributes no job id, no ``profiles_scanned``/``absent`` entry and no ``<root>``
    attribution — the same envelope a home with no cron store at all produces.
    """
    read_at = int(time.time()) if now is None else int(now)
    root = Path(home)
    gate = ProfileGate.from_config(cfg) if gate is None else gate
    targets: list[tuple[str | None, Path]] = []
    if gate.allows(DEFAULT_PROFILE):
        targets.append((None, root / "cron"))
    targets.extend((profile.name, profile / "cron") for profile in _profile_dirs(root, gate))

    rows = [
        _cron_row(
            profile,
            cron_dir,
            read_at=read_at,
            tmp_root=tmp_root,
            copy_small_max_bytes=copy_small_max_bytes,
            pid_alive=pid_alive,
        )
        for profile, cron_dir in targets
    ]
    with_store = [row for row in rows if row["jobs"] and row["jobs"]["exists"]]
    # DESIGN §3.2 optional-artifact rule (M1d F2): cron is not installed on every
    # profile, so an absent cron dir or jobs.json is a skippable, never unreachable.
    # An *unreadable* dir is not absent, though: it is counted as an excluded source so
    # the same envelope cannot be read as proof that no cron jobs exist (F4, issue #11).
    absent = [
        row["profile"]
        for row in rows
        if not row["unreadable"]
        and (not row["exists"] or (row["jobs"] is not None and not row["jobs"]["exists"]))
    ]
    excluded = [row for row in rows if row["unreadable"]]
    value = {
        "cron": rows,
        "count": len(with_store),
        "profiles_scanned": len(rows),
        "absent": absent,
        "excluded": [row["profile"] for row in excluded],
    }
    unreadable = [row for row in with_store if row["jobs"]["error"]]
    if unreadable:
        named = ", ".join(row["profile"] or "<root>" for row in unreadable)
        return envelope(
            "state.cron",
            value=value,
            state="unknown",
            source="cron/ per profile",
            reason=f"jobs.json exists but is unreadable for: {named}",
            code="E_PARSE",
            read_at=read_at,
        )
    if not with_store:
        if excluded:
            # Every cron dir we could see was unreadable: that is not "no cron jobs".
            named = ", ".join(row["profile"] or "<root>" for row in excluded)
            return envelope(
                "state.cron",
                value=value,
                state="unreachable",
                source="cron/ per profile",
                reason=f"cron present but unreadable for: {named}",
                code="E_FORBIDDEN",
                read_at=read_at,
                excluded_sources=len(excluded),
            )
        return envelope(
            "state.cron",
            value=value,
            state="empty",
            source="cron/ per profile",
            reason=(
                "no cron jobs.json present for root or any profile"
                if rows
                else "no cron jobs.json in scope: the allowlist admits no profile cron "
                "store and no default-profile host cron store"
            ),
            read_at=read_at,
        )
    skipped = ", ".join(profile or "<root>" for profile in absent)
    return envelope(
        "state.cron",
        value=value,
        state="ok",
        source="cron/ per profile",
        reason=f"cron absent (optional) for: {skipped}" if absent else "",
        read_at=read_at,
        excluded_sources=len(excluded),
    )


def _cron_row(
    profile: str | None,
    cron_dir: Path,
    *,
    read_at: int,
    tmp_root: str | Path | None,
    copy_small_max_bytes: int | None,
    pid_alive: Any,
) -> dict[str, Any]:
    exists = cron_dir.is_dir()
    unreadable = False
    # ``Path.is_dir`` swallows OSError, so a permission-denied path can look missing, and a
    # mode-000 directory still stats fine through its parent. Probe both ways to tell
    # "not installed" (optional artifact, DESIGN §3.2) from "installed but unlistable"
    # (F4, issue #11): the latter must not be reported as ``absent``, because absence there
    # is unproven.
    if exists:
        try:
            os.listdir(cron_dir)
        except PermissionError:
            unreadable = True
        except OSError:
            pass
    else:
        try:
            cron_dir.stat()
        except PermissionError:
            unreadable = True
        except OSError:
            pass
    row: dict[str, Any] = {
        "profile": profile,
        "path": str(cron_dir),
        "exists": exists,
        "unreadable": unreadable,
        "jobs": None,
        "ticker_heartbeat": None,
        "ticker_last_success": None,
        "executions": None,
        "locks": {},
    }
    if not exists or unreadable:
        # Unlistable means every read below would be a guess at best and a bare
        # ``PermissionError`` at worst — ``Path.is_file`` only swallows EACCES from
        # Python 3.13 on, so on 3.11/3.12 an unsearchable parent escapes the collector
        # entirely. Neither outcome is acceptable: report the row as unreadable and let
        # the caller count it as an excluded source.
        return row

    jobs_path = cron_dir / "jobs.json"
    row["jobs"] = _read_jobs(jobs_path, read_at)
    row["ticker_heartbeat"] = _read_ticker_heartbeat(
        cron_dir / "ticker_heartbeat", read_at, pid_alive
    )
    row["ticker_last_success"] = _read_epoch_marker(cron_dir / "ticker_last_success", read_at)
    row["executions"] = _read_executions(
        cron_dir / "executions.db",
        read_at=read_at,
        tmp_root=tmp_root,
        copy_small_max_bytes=copy_small_max_bytes,
    )
    for name in (".tick.lock", ".jobs.lock"):
        lock = cron_dir / name
        row["locks"][name] = {
            "exists": lock.exists(),
            "age_s": _path_age(lock, read_at) if lock.exists() else None,
        }
    return row


def _read_jobs(path: Path, read_at: int) -> dict[str, Any]:
    result: dict[str, Any] = {
        "path": str(path),
        "exists": path.is_file(),
        "count": None,
        "detail": [],
        "updated_at": None,
        "age_s": None,
        "error": None,
    }
    if not path.is_file():
        return result
    result["age_s"] = _path_age(path, read_at)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        result["error"] = f"unparseable: {exc}"
        return result
    jobs = data.get("jobs") if isinstance(data, dict) else data
    if isinstance(jobs, list):
        result["count"] = len(jobs)
        result["detail"] = [
            _job_detail_row(job, read_at) for job in jobs[:_MAX_JOB_ROWS] if isinstance(job, dict)
        ]
    else:
        result["error"] = "jobs.json has no jobs list"
    if isinstance(data, dict):
        result["updated_at"] = parse_timestamp(data.get("updated_at"))
    return result


def _job_detail_row(job: dict[str, Any], read_at: int) -> dict[str, Any]:
    """One scheduled job's timings, as collected (rules own every verdict)."""

    next_ts = parse_timestamp(job.get("next_run_at"))
    last_ts = parse_timestamp(job.get("last_run_at"))
    next_run_at = int(next_ts) if isinstance(next_ts, (int, float)) else None
    last_run_at = int(last_ts) if isinstance(last_ts, (int, float)) else None
    timeout = job.get("timeout_s")
    if not isinstance(timeout, int) or isinstance(timeout, bool):
        timeout = job.get("timeout")
    if not isinstance(timeout, int) or isinstance(timeout, bool):
        timeout = None
    return {
        "id": str(job.get("id") or job.get("name") or ""),
        "name": job.get("name"),
        "enabled": job.get("enabled"),
        "state": job.get("state"),
        "schedule": job.get("schedule") if isinstance(job.get("schedule"), str) else None,
        "next_run_at": next_run_at,
        "next_run_age_s": (
            max(0, read_at - next_run_at)
            if isinstance(next_run_at, int) and next_run_at <= read_at
            else None
        ),
        "last_run_at": last_run_at,
        "last_run_age_s": (max(0, read_at - last_run_at) if isinstance(last_run_at, int) else None),
        "last_status": job.get("last_status"),
        "failure_streak": job.get("failure_streak"),
        "timeout_s": timeout,
    }


def _read_ticker_heartbeat(path: Path, read_at: int, pid_alive: Any) -> dict[str, Any]:
    result: dict[str, Any] = {
        "path": str(path),
        "exists": path.is_file(),
        "age_s": None,
        "content_epoch": None,
        "content_age_s": None,
        "writer_pid": None,
        "writer_alive": None,
        "error": None,
    }
    if not path.is_file():
        return result
    result["age_s"] = _path_age(path, read_at)
    try:
        text = path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        result["error"] = f"unreadable: {exc}"
        return result
    parts = text.split()
    if parts:
        try:
            epoch = float(parts[0])
        except ValueError:
            result["error"] = f"unexpected ticker_heartbeat content: {text[:80]!r}"
        else:
            result["content_epoch"] = epoch
            result["content_age_s"] = max(0, int(read_at - epoch))
    if len(parts) > 1 and parts[1].isdigit():
        pid = int(parts[1])
        result["writer_pid"] = pid
        result["writer_alive"] = bool(pid_alive(pid))
    return result


def _read_epoch_marker(path: Path, read_at: int) -> dict[str, Any]:
    result: dict[str, Any] = {
        "path": str(path),
        "exists": path.is_file(),
        "age_s": None,
        "content_epoch": None,
        "content_age_s": None,
        "error": None,
    }
    if not path.is_file():
        return result
    result["age_s"] = _path_age(path, read_at)
    try:
        epoch = float(path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError) as exc:
        result["error"] = f"unparseable: {exc}"
        return result
    result["content_epoch"] = epoch
    result["content_age_s"] = max(0, int(read_at - epoch))
    return result


def _read_executions(
    path: Path,
    *,
    read_at: int,
    tmp_root: str | Path | None,
    copy_small_max_bytes: int | None,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "path": str(path),
        "exists": path.is_file(),
        "tier": None,
        "counts": {},
        "total": 0,
        "last_by_job": {},
        "code": None,
        "reason": None,
    }
    if not path.is_file():
        return result
    if tmp_root is None:
        result["code"] = "E_PARSE"
        result["reason"] = "no tmp_root supplied for SQLite tiers"
        return result
    kwargs: dict[str, Any] = {"tmp_root": tmp_root}
    if copy_small_max_bytes is not None:
        kwargs["copy_small_max_bytes"] = copy_small_max_bytes
    with read_db(path, **kwargs) as db:
        result["tier"] = db.tier
        if not db.ok or db.conn is None:
            result["code"] = db.code or "E_PARSE"
            result["reason"] = db.reason
            return result
        if not table_has(db.conn, "executions"):
            result["code"] = "E_SCHEMA_MISMATCH"
            result["reason"] = "executions table absent (feature-detected)"
            return result
        try:
            rows = db.conn.execute(
                "SELECT status, COUNT(*) FROM executions GROUP BY status"
            ).fetchall()
            last_rows = db.conn.execute(
                "SELECT job_id, status, started_at FROM executions "
                "WHERE job_id IS NOT NULL ORDER BY started_at DESC"
            ).fetchall()
        except sqlite3.Error as exc:
            result["code"] = "E_PARSE"
            result["reason"] = f"executions query failed: {exc}"
            return result
    last_by_job: dict[str, dict[str, Any]] = {}
    for job_id, status, started_at in last_rows:
        key = str(job_id)
        if key in last_by_job:
            continue
        started = int(started_at) if isinstance(started_at, (int, float)) else None
        last_by_job[key] = {
            "status": str(status),
            "started_at": started,
            "age_s": max(0, read_at - started) if started is not None else None,
        }
    result["last_by_job"] = last_by_job
    counts = {str(status): int(count) for status, count in rows}
    result["counts"] = dict(sorted(counts.items()))
    result["total"] = sum(counts.values())
    return result


def _aggregate(
    signal: str,
    *,
    rows: list[dict[str, Any]],
    files: list[dict[str, Any]],
    noun: str,
    empty_reason: str,
    read_at: int,
) -> dict[str, Any]:
    readable = [row for row in files if row["readable"]]
    unreachable = [row for row in files if row["tier"] == "unreachable"]
    value = {"rows": rows, "files": files, "count": len(rows)}
    source = "state.db#state_meta (root + profiles)"
    if not files:
        # Nothing is in scope: the allowlist admits no profile directory, and the
        # host-level ``state.db`` belongs to the default profile (read only when the
        # allowlist names ``"default"``).  An empty scope is a successful empty read — not
        # ``E_NOT_FOUND``, which would claim the home was probed and had no database.
        return envelope(
            signal,
            value=value,
            state="empty",
            source=source,
            reason=(
                "no state.db in scope: the allowlist admits no profile database and no "
                "default-profile host database"
            ),
            read_at=read_at,
        )
    if not readable:
        absent = [row for row in files if row.get("exists") is False]
        if absent and len(absent) == len(files):
            return envelope(
                signal,
                value=value,
                state="unreachable",
                source=source,
                reason=(
                    "no state.db present on the scanned home(s): "
                    + ", ".join(str(row["path"]) for row in absent[:3])
                ),
                code="E_NOT_FOUND",
                read_at=read_at,
            )
        if unreachable:
            details = "; ".join(f"{row['path']}: {row['reason']}" for row in unreachable[:3])
            return envelope(
                signal,
                value=value,
                state="unreachable",
                source=source,
                reason=f"no state.db readable; {details}",
                code="E_LOCK_ABSENT_RO_FAIL",
                read_at=read_at,
            )
        return envelope(
            signal,
            value=value,
            state="unknown",
            source=source,
            reason="no state.db present or readable with state_meta",
            code="E_SCHEMA_MISMATCH",
            read_at=read_at,
        )
    if not rows:
        return envelope(
            signal,
            value=value,
            state="empty",
            source=source,
            reason=empty_reason,
            read_at=read_at,
        )
    reason = ""
    if unreachable:
        reason = f"{len(unreachable)} state.db file(s) unreachable and excluded"
    return envelope(
        signal,
        value=value,
        state="ok",
        source=source,
        reason=reason,
        read_at=read_at,
        # F4 / issue #11: this is a *partial* read. The state stays ``ok`` (the rows that
        # were read are still good) but the exclusion is now machine-readable, so a
        # lifecycle consumer cannot mistake "absent from the subset I could read" for
        # "absent".
        excluded_sources=len(unreachable),
    )


def _profile_dirs(root: Path, gate: ProfileGate | None = None) -> list[Path]:
    profiles = root / "profiles"
    try:
        entries = sorted(profiles.iterdir(), key=lambda item: item.name)
    except OSError:
        return []
    return [
        entry
        for entry in entries
        if entry.is_dir()
        and not entry.name.endswith(".deleted")
        and (gate is None or gate.allows(entry.name))
    ]


def _decode_state_json(raw: Any) -> tuple[dict[str, Any] | None, str | None]:
    if isinstance(raw, dict):
        return raw, None
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8", errors="replace")
    if not isinstance(raw, str):
        return None, f"unexpected state_meta value type {type(raw).__name__}"
    try:
        data = json.loads(raw)
    except ValueError as exc:
        return None, f"invalid JSON: {exc}"
    if not isinstance(data, dict):
        return None, f"expected JSON object, got {type(data).__name__}"
    return data, None


def _age(stamp: float | None, read_at: int) -> int | None:
    if stamp is None:
        return None
    return max(0, int(read_at - stamp))


def _path_age(path: Path, read_at: int) -> int:
    try:
        return max(0, read_at - int(os.stat(path).st_mtime))
    except OSError:
        return 0


def _opt_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str) and value.strip().lstrip("-").isdigit():
        return int(value.strip())
    return None


def _opt_str(value: Any) -> str | None:
    return value if isinstance(value, str) else None
