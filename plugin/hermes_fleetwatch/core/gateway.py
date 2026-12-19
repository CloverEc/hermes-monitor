"""Gateway liveness collection (DESIGN §5.1) — signals only, no verdicts beyond consensus.

Everything here is a read of host-local files plus ``os.kill(pid, 0)`` probes:

* ``<home>/gateway.pid`` and every ``profiles/*/gateway.lock`` (pid records),
* ``state/gateway.heartbeat`` (writer pid + ``updated_at``),
* ``state/gateway.lifecycle.json`` (phase/pid),
* ``gateway_state.json`` (per-platform map, ``served_profiles``, session store, code sha),
* ``gateway_heartbeats`` rows in ``state.db`` via :mod:`hermes_fleetwatch.core.sqlite_ro`.

Two rules from the owner's design drive the shape:

1. **Topology first.** Distinct live pids decide ``multiplex`` (one gateway serving more
   than one profile) versus ``multi-gateway`` (one process per profile/home). Consensus is
   computed *per pid* and never merged across gateways.
2. **Never trust the literal ``running`` string.** A status or platform state is only
   ``running`` when its writer timestamp is inside the age cutoff *and* the pid is alive;
   otherwise it is reported as stale/unknown with the literal kept alongside.

``auth.json`` is never opened: credential trouble is judged from ``error_code`` values and
(§5.1 secondary source) the log collector.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Final

from . import envelope
from .config import Config
from .proc import RunFn, run_argv
from .proc import pid_alive as default_pid_alive
from .profile_scope import ProfileGate
from .sqlite_ro import read_db, table_has

__all__ = [
    "AUTH_ERROR_CODES",
    "GATEWAY_SIGNALS",
    "collect_gateway",
    "parse_timestamp",
]

GATEWAY_SIGNALS: Final[tuple[str, ...]] = (
    "gateway.pid",
    "gateway.locks",
    "gateway.heartbeat",
    "gateway.lifecycle",
    "gateway.state",
    "gateway.heartbeats",
    "gateway.topology",
    "gateway.consensus",
)

#: Platform ``error_code`` values DESIGN §5.1 names as credential/auth anomalies.
AUTH_ERROR_CODES: Final[frozenset[str]] = frozenset(
    {
        "adapter_unavailable",
        "whatsapp_unpaired",
        "token_in_use_elsewhere",
        "multiplex_shared_ingress",
        "multiplex_no_shared_listener",
    }
)

#: Platform states that claim liveness; they need a fresh timestamp to mean anything.
_LIVE_STATES: Final[frozenset[str]] = frozenset({"running", "connected", "ok", "healthy"})


@dataclass(frozen=True)
class _PidRecord:
    """One ``gateway.pid``/``gateway.lock`` record."""

    path: Path
    pid: int | None
    profile: str | None
    hermes_home: str | None
    parse_error: str | None
    #: Kernel start time the writer recorded (``start_time``/``create_time``), if any.
    #: Boot artifacts are judged by pid-alive + this value, never by file mtime.
    start_time: float | None = None

    @property
    def label(self) -> str:
        return self.profile or "root"


def collect_gateway(
    home: str | Path,
    cfg: Config,
    *,
    run: RunFn = run_argv,
    pid_alive: Any = default_pid_alive,
    now: int | None = None,
    tmp_root: str | Path | None = None,
    copy_small_max_bytes: int | None = None,
    gate: ProfileGate | None = None,
) -> dict[str, dict[str, Any]]:
    """Collect every §5.1 gateway signal for one home.

    Returns a mapping of signal name to a DESIGN §3.2 envelope. ``run`` is the read-only
    proc seam (``proc.run_argv``): it is used for ``ps -o lstart= -p <pid>``, which is how
    a recorded start time is checked against the live process. The default ``pid_alive``
    is the probe-only ``os.kill(pid, 0)`` helper; tests inject a fake so no real process
    table is touched.

    ``gate`` (``sessions.allow_profiles``) drops hidden profiles from every gateway
    surface at the source: no ``profiles/<name>/gateway.lock`` is opened, no
    ``served_profiles``/``parked_profiles`` entry survives, no ``platforms`` row and no
    ``gateway_heartbeats`` row is emitted, so ``gateway.topology`` cannot count them.
    """
    read_at = int(time.time()) if now is None else int(now)
    root = Path(home)
    gate = ProfileGate.from_config(cfg) if gate is None else gate
    stall_s = int(cfg.thresholds.heartbeat_stall_s)

    pid_record = _read_pid_file(root / "gateway.pid", profile=None, read_at=read_at)
    locks = _read_profile_locks(root, read_at=read_at, gate=gate)
    heartbeat = _read_heartbeat(root / "state" / "gateway.heartbeat", read_at, stall_s)
    lifecycle = _read_lifecycle(
        root / "state" / "gateway.lifecycle.json", read_at, pid_alive=pid_alive, run=run
    )
    state = _read_gateway_state(root / "gateway_state.json", read_at, stall_s, gate=gate)
    heartbeats = _read_heartbeats_table(
        root / "state.db",
        read_at=read_at,
        stall_s=stall_s,
        tmp_root=tmp_root,
        copy_small_max_bytes=copy_small_max_bytes,
        gate=gate,
    )

    records = [pid_record, *locks]
    views = [_record_view(record, pid_alive, run, read_at) for record in records]
    live_pids = {view["pid"] for view in views if view["alive"]}
    served = state["value"].get("served_profiles", []) if isinstance(state["value"], dict) else []
    topology = _topology(live_pids, locks, served, read_at)

    consensus = _consensus(
        views=views,
        heartbeat=heartbeat,
        lifecycle=lifecycle,
        state=state,
        heartbeats=heartbeats,
        read_at=read_at,
        topology=topology["value"]["mode"],
    )

    return {
        "gateway.pid": _pid_envelope(pid_record, pid_alive, read_at, run),
        "gateway.locks": _locks_envelope(locks, pid_alive, read_at, run),
        "gateway.heartbeat": heartbeat,
        "gateway.lifecycle": lifecycle,
        "gateway.state": state,
        "gateway.heartbeats": heartbeats,
        "gateway.topology": topology,
        "gateway.consensus": consensus,
    }


#: Discriminator override hook (tests can monkeypatch this module-level mapping).


def _read_pid_file(path: Path, *, profile: str | None, read_at: int) -> _PidRecord:
    data, err = _load_json(path)
    if data is None:
        return _PidRecord(path, None, profile, None, err)
    pid = _as_pid(data.get("pid"))
    hermes_home = data.get("hermes_home")
    return _PidRecord(
        path=path,
        pid=pid,
        profile=profile,
        hermes_home=hermes_home if isinstance(hermes_home, str) else None,
        parse_error=None if pid is not None else "pid field missing or invalid",
        start_time=_recorded_start_time(
            data.get("start_time"), data.get("create_time"), data.get("started_at")
        ),
    )


def _read_profile_locks(
    home: Path, *, read_at: int, gate: ProfileGate | None = None
) -> list[_PidRecord]:
    profiles_dir = home / "profiles"
    try:
        entries = sorted(profiles_dir.iterdir(), key=lambda item: item.name)
    except OSError:
        return []
    locks: list[_PidRecord] = []
    for entry in entries:
        if not entry.is_dir() or entry.name.endswith(".deleted"):
            continue
        if gate is not None and not gate.allows(entry.name):
            # A hidden profile's lock file is never stat-ed or read.
            continue
        lock = entry / "gateway.lock"
        if not lock.is_file():
            continue
        locks.append(_read_pid_file(lock, profile=entry.name, read_at=read_at))
    return locks


def _record_view(
    record: _PidRecord,
    pid_alive: Callable[[int], bool],
    run: RunFn = run_argv,
    read_at: int | None = None,
) -> dict[str, Any]:
    """One pid record judged the DESIGN §5.1 way: pid-alive + recorded start time.

    File mtime is reported for information only — boot artifacts (``gateway.pid``,
    ``gateway.lock``, ``gateway.lifecycle.json``) stay in place for the whole life of a
    healthy gateway, so ageing them past a freshness budget produced false staleness
    (RV-M1 R-B3-1).
    """
    alive = bool(record.pid is not None and pid_alive(record.pid))
    match: bool | None = None
    detail = "not alive; start time not compared"
    if alive and record.pid is not None:
        match, detail = _start_time_verdict(record.pid, record.start_time, run)
    if not alive:
        verdict = "dead"
    elif match is False:
        verdict = "reused"
    else:
        verdict = "live"
    return {
        "label": record.label,
        "profile": record.profile,
        "path": str(record.path),
        "pid": record.pid,
        "hermes_home": record.hermes_home,
        "alive": alive,
        "verdict": verdict,
        "parse_error": record.parse_error,
        "start_time": record.start_time,
        "start_time_match": match,
        "start_time_detail": detail,
        "file_age_s": _file_age(record.path, read_at),
    }


def _normalize_lstart(text: str) -> str | None:
    """Collapse ``ps -o lstart=``'s padding so the value compares as one format."""
    collapsed = " ".join(text.split())
    return collapsed or None


def _local_lstart(epoch: float) -> str:
    """Render an epoch the way ``ps -o lstart=`` prints it (local time, day padded)."""
    moment = datetime.fromtimestamp(epoch)
    return f"{moment.strftime('%a %b')} {moment.day:>2} {moment.strftime('%H:%M:%S %Y')}"


def _ps_start_time(pid: int, run: RunFn) -> str | None:
    """``ps -o lstart= -p <pid>`` through the proc seam; ``None`` when unverifiable."""
    try:
        rc, out = run(["ps", "-o", "lstart=", "-p", str(pid)])
    except OSError:
        return None
    if rc != 0:
        return None
    return _normalize_lstart(out)


#: Maximum allowed distance between the recorded start time and `ps -o lstart=`.
#: Locks may fingerprint a different boot event than the pid file (live host: 111 s
#: apart), while a genuine pid reuse differs by days (DESIGN §5.1, M1d F1).
START_TIME_TOLERANCE_S: Final = 3600.0

#: Plausible epoch-second window for a process start (2001-09-09 .. 2103-01-01).
_EPOCH_S_MIN: Final = 1_000_000_000.0
_EPOCH_S_MAX: Final = 4_200_000_000.0

#: Scales upstream writers use for `start_time`: seconds, macOS ``create_time * 100``
#: (centiseconds, live-verified), milliseconds, microseconds.
_START_TIME_SCALES: Final = (1.0, 100.0, 1000.0, 1_000_000.0)


def _normalize_start_time(recorded: float | None) -> float | None:
    """Recorded ``start_time`` -> epoch seconds, or ``None`` when unusable (§5.1 F1).

    Upstream writes the same field at several scales: epoch seconds in older locks,
    epoch milliseconds, and on macOS ``round(process_birth() * 100)`` — centiseconds.
    The live host's ``179657828738`` is that centisecond value (``1796578287.38`` s,
    matching ``ps -o lstart=``); reading it as milliseconds yields 1975 and a bogus
    "pid reused". Pick the scale that lands in a plausible process-start window; a
    value that fits none (the ``< 1e9`` boot-relative sentinel, ``0``, junk) means
    "no record" and the caller degrades to pid-alive only instead of guessing.
    """
    if recorded is None:
        return None
    try:
        number = float(recorded)
    except (TypeError, ValueError):
        return None
    if number <= 0:
        return None
    for scale in _START_TIME_SCALES:
        seconds = number / scale
        if _EPOCH_S_MIN <= seconds <= _EPOCH_S_MAX:
            return seconds
    return None


def _lstart_epoch(text: str) -> float | None:
    """Parse normalized ``ps -o lstart=`` output back into epoch seconds."""
    try:
        moment = datetime.strptime(text, "%a %b %d %H:%M:%S %Y")
    except ValueError:
        return None
    return moment.timestamp()


def _recorded_start_time(*values: Any) -> float | None:
    """First raw start-time candidate, kept at its recorded scale (M1d F1).

    Numbers are not rescaled here so :func:`_normalize_start_time` can pick the scale;
    ISO-8601 strings (``started_at``) come back as epoch seconds already.
    """
    for value in values:
        if value is None or isinstance(value, bool):
            continue
        if isinstance(value, (int, float)):
            return float(value)
        if isinstance(value, str):
            text = value.strip()
            if not text:
                continue
            try:
                return float(text)
            except ValueError:
                parsed = parse_timestamp(text)
                if parsed is not None:
                    return parsed
    return None


def _start_time_verdict(pid: int, recorded: float | None, run: RunFn) -> tuple[bool | None, str]:
    """Compare the recorded start time with the live process's (RV-M1 R-B3-1, M1d F1).

    Returns ``(True, ...)`` within :data:`START_TIME_TOLERANCE_S`, ``(False, ...)`` when
    the pid now belongs to a different process ("pid reused"), and ``(None, ...)`` when
    there is nothing to compare — an unverifiable probe must not downgrade a gateway.
    """
    if recorded is None:
        return None, "no recorded start time; pid-alive only"
    expected_epoch = _normalize_start_time(recorded)
    if expected_epoch is None:
        return None, f"recorded start time {recorded:g} is an unusable sentinel; pid-alive only"
    observed = _ps_start_time(pid, run)
    if observed is None:
        return None, "process start time unverifiable (ps gave no answer)"
    observed_epoch = _lstart_epoch(observed)
    if observed_epoch is None:
        return None, f"ps start time {observed!r} unparseable; pid-alive only"
    drift = abs(observed_epoch - expected_epoch)
    if drift <= START_TIME_TOLERANCE_S:
        return True, f"start time matches ps within {START_TIME_TOLERANCE_S:.0f}s ({observed})"
    return False, (
        f"pid reused: ps says {observed!r}, record says {_local_lstart(expected_epoch)!r} "
        f"({drift:.0f}s apart, tolerance {START_TIME_TOLERANCE_S:.0f}s)"
    )


def _pid_envelope(
    record: _PidRecord, pid_alive: Any, read_at: int, run: RunFn = run_argv
) -> dict[str, Any]:
    source = str(record.path)
    if not record.path.exists():
        return envelope(
            "gateway.pid",
            value=None,
            state="unreachable",
            source=source,
            reason="gateway.pid not found — no gateway pid to probe on this home",
            code="E_NOT_FOUND",
            read_at=read_at,
        )
    view = _record_view(record, pid_alive, run, read_at)
    if record.parse_error:
        return envelope(
            "gateway.pid",
            value=view,
            state="unknown",
            source=source,
            reason=f"unparseable pid record: {record.parse_error}",
            code="E_PARSE",
            read_at=read_at,
        )
    if view["verdict"] == "reused":
        return envelope(
            "gateway.pid",
            value=view,
            state="unknown",
            source=source,
            reason=view["start_time_detail"],
            code="E_PID_REUSED",
            read_at=read_at,
        )
    return envelope(
        "gateway.pid",
        value=view,
        state="ok",
        source=source,
        reason="" if view["alive"] else f"pid {record.pid} is not alive",
        read_at=read_at,
    )


def _locks_envelope(
    locks: list[_PidRecord], pid_alive: Any, read_at: int, run: RunFn = run_argv
) -> dict[str, Any]:
    source = "profiles/*/gateway.lock"
    if not locks:
        return envelope(
            "gateway.locks",
            value=[],
            state="empty",
            source=source,
            reason="no per-profile gateway.lock files",
            read_at=read_at,
        )
    rows = [_record_view(record, pid_alive, run, read_at) for record in locks]
    reused = [row["label"] for row in rows if row["verdict"] == "reused"]
    if reused:
        return envelope(
            "gateway.locks",
            value=rows,
            state="unknown",
            source=source,
            reason=f"pid reused by another process for profile(s): {', '.join(reused)}",
            code="E_PID_REUSED",
            read_at=read_at,
        )
    return envelope("gateway.locks", value=rows, state="ok", source=source, read_at=read_at)


def _read_heartbeat(path: Path, read_at: int, stall_s: int) -> dict[str, Any]:
    source = str(path)
    data, err = _load_json(path)
    if data is None:
        return envelope(
            "gateway.heartbeat",
            value=None,
            state="unreachable" if _absent_input(err) else "unknown",
            source=source,
            reason=f"gateway heartbeat unavailable: {err}",
            code="E_NOT_FOUND" if _absent_input(err) else "E_PARSE",
            read_at=read_at,
        )
    pid = _as_pid(data.get("pid"))
    stamp = _first_timestamp(data.get("updated_at"), data.get("written_at"), data.get("ts"))
    age = _age(stamp, read_at)
    if age is None:
        age = _file_age(path, read_at)
    fresh = age <= stall_s
    value = {
        "pid": pid,
        "updated_at": stamp,
        "age_s": age,
        "fresh": fresh,
        "loop_tick_socket": data.get("loop_tick_socket"),
        "loop_tick_tcp_port": data.get("loop_tick_tcp_port"),
    }
    return envelope(
        "gateway.heartbeat",
        value=value,
        state="ok" if fresh else "stale",
        source=source,
        reason="" if fresh else f"heartbeat age {age}s exceeds {stall_s}s cutoff",
        code=None if fresh else "E_STALE_BUDGET",
        read_at=read_at,
        staleness_s=age,
    )


def _read_lifecycle(
    path: Path,
    read_at: int,
    *,
    pid_alive: Any = default_pid_alive,
    run: RunFn = run_argv,
) -> dict[str, Any]:
    """``gateway.lifecycle.json`` is phase evidence keyed to a live pid (no age budget).

    The record is written once at boot and never refreshed, so its mtime says nothing
    about health (RV-M1 R-B3-1): a 48 h-old file whose pid is still alive *and* still
    the same process (recorded start time matches) is ``ok``.
    """
    source = str(path)
    data, err = _load_json(path)
    if data is None:
        return envelope(
            "gateway.lifecycle",
            value=None,
            state="unreachable" if _absent_input(err) else "unknown",
            source=source,
            reason=f"lifecycle record unavailable: {err}",
            code="E_NOT_FOUND" if _absent_input(err) else "E_PARSE",
            read_at=read_at,
        )
    pid = _as_pid(data.get("pid"))
    recorded = _recorded_start_time(
        data.get("start_time"), data.get("create_time"), data.get("started_at")
    )
    alive = bool(pid is not None and pid_alive(pid))
    match: bool | None = None
    detail = "no live pid to compare"
    if alive and pid is not None:
        match, detail = _start_time_verdict(pid, recorded, run)
    value = {
        "phase": data.get("phase"),
        "pid": pid,
        "started_at": data.get("started_at"),
        "create_time": data.get("create_time"),
        "start_time_match": match,
        "start_time_detail": detail,
        "alive": alive,
        "file_age_s": _file_age(path, read_at),
    }
    if pid is None:
        return envelope(
            "gateway.lifecycle",
            value=value,
            state="unknown",
            source=source,
            reason="lifecycle record has no usable pid",
            code="E_PARSE",
            read_at=read_at,
        )
    if not alive:
        return envelope(
            "gateway.lifecycle",
            value=value,
            state="unknown",
            source=source,
            reason=f"lifecycle pid {pid} is not alive — phase describes no running gateway",
            code="E_NOT_FOUND",
            read_at=read_at,
        )
    if match is False:
        return envelope(
            "gateway.lifecycle",
            value=value,
            state="unknown",
            source=source,
            reason=detail,
            code="E_PID_REUSED",
            read_at=read_at,
        )
    return envelope(
        "gateway.lifecycle",
        value=value,
        state="ok",
        source=source,
        reason=f"phase {data.get('phase')!r} attested by live pid {pid}",
        read_at=read_at,
    )


def _read_gateway_state(
    path: Path, read_at: int, stall_s: int, gate: ProfileGate | None = None
) -> dict[str, Any]:
    source = str(path)
    data, err = _load_json(path)
    if data is None:
        return envelope(
            "gateway.state",
            value=None,
            state="unreachable" if _absent_input(err) else "unknown",
            source=source,
            reason=f"gateway_state.json unavailable: {err}",
            code="E_NOT_FOUND" if _absent_input(err) else "E_PARSE",
            read_at=read_at,
        )

    updated_raw = data.get("updated_at")
    updated = _first_timestamp(updated_raw)
    state_age = _age(updated, read_at)
    if state_age is None:
        state_age = _file_age(path, read_at)
    state_fresh = state_age <= stall_s

    platforms = _platform_entries(data.get("platforms"), read_at, stall_s)
    if gate is not None:
        # Host-level rows (no profile attribution) stay; a row owned by — or a legacy flat
        # row whose platform key names — a hidden profile is dropped so neither the row nor
        # its auth anomaly is countable (Q1b C4).
        denied = gate.denied_in(path.parent)
        platforms = [row for row in platforms if not _platform_row_hidden(row, gate, denied)]
    anomalies = [row for row in platforms if row["auth_anomaly"]]
    session_store = data.get("session_store")
    session_status = session_store.get("status") if isinstance(session_store, dict) else None
    literal = data.get("gateway_state")
    literal_trusted = bool(literal in _LIVE_STATES and state_fresh)
    effective = literal if literal_trusted else ("stale" if literal in _LIVE_STATES else literal)

    value = {
        "pid": _as_pid(data.get("pid")),
        "literal_state": literal,
        "effective_state": effective,
        "updated_at": updated,
        "age_s": state_age,
        "fresh": state_fresh,
        "exit_reason": data.get("exit_reason"),
        "restart_requested": data.get("restart_requested"),
        "active_agents": data.get("active_agents"),
        "served_profiles": _scoped_names(data.get("served_profiles"), gate),
        "parked_profiles": _scoped_names(data.get("parked_profiles"), gate),
        "session_store_status": session_status,
        "code_sha": data.get("code_sha"),
        "code_version": data.get("code_version"),
        "multiplex_standalone_reason": data.get("multiplex_standalone_reason"),
        "platforms": platforms,
        "auth_anomalies": anomalies,
        "auth_error_codes": sorted({row["error_code"] for row in anomalies}),
    }
    if not state_fresh:
        return envelope(
            "gateway.state",
            value=value,
            state="stale",
            source=source,
            reason=(
                f"gateway_state.json age {state_age}s exceeds {stall_s}s cutoff; "
                f"literal state {literal!r} not trusted"
            ),
            code="E_STALE_BUDGET",
            read_at=read_at,
            staleness_s=state_age,
        )
    return envelope(
        "gateway.state",
        value=value,
        state="ok",
        source=source,
        reason="" if not anomalies else f"{len(anomalies)} platform auth anomaly signal(s)",
        read_at=read_at,
        staleness_s=state_age,
    )


def _platform_entries(raw: Any, read_at: int, stall_s: int) -> list[dict[str, Any]]:
    """Normalize the platform map.

    Production emits ``{profile: {platform: {...}}}``; older/flat logs use
    ``platform`` or ``profile:platform`` keys. Both shapes are accepted.
    """
    if not isinstance(raw, dict):
        return []
    rows: list[dict[str, Any]] = []
    for key, entry in raw.items():
        if not isinstance(key, str) or not isinstance(entry, dict):
            continue
        if "state" not in entry and any(isinstance(sub, dict) for sub in entry.values()):
            for sub_key, sub_entry in entry.items():
                if isinstance(sub_key, str) and isinstance(sub_entry, dict):
                    rows.append(_platform_row(key, sub_key, sub_entry, read_at, stall_s))
            continue
        profile, _, platform = key.rpartition(":")
        if not platform:
            platform, profile = key, ""
        rows.append(_platform_row(profile or None, platform, entry, read_at, stall_s))
    rows.sort(key=lambda row: ((row["profile"] or ""), row["platform"]))
    return rows


def _platform_row_hidden(row: Mapping[str, Any], gate: ProfileGate, denied: frozenset[str]) -> bool:
    """True when a normalized platform row discloses a hidden profile.

    Attributed rows use the ordinary allowlist test.  Legacy flat rows (``platform`` key
    without ``profile:``) have no profile column, but a key such as ``qa-profile-nx`` still
    names one; a substring test is correct here because the row is unattributable anyway.
    """
    profile = row.get("profile")
    if profile is not None:
        return not gate.allows(profile)
    return gate.mentions_denied(row.get("platform"), denied)


def _platform_row(
    profile: str | None,
    platform: str,
    entry: dict[str, Any],
    read_at: int,
    stall_s: int,
) -> dict[str, Any]:
    stamp = _first_timestamp(entry.get("updated_at"))
    age = _age(stamp, read_at)
    fresh = age is not None and age <= stall_s
    literal = entry.get("state")
    error_code = entry.get("error_code")
    error_code = error_code if isinstance(error_code, str) else None
    needs_attention = bool(entry.get("needs_attention"))
    if literal in _LIVE_STATES and not fresh:
        effective = "stale"
    elif needs_attention:
        effective = "attention"
    else:
        effective = literal if isinstance(literal, str) else "unknown"
    return {
        "profile": profile,
        "platform": platform,
        "literal_state": literal,
        "effective_state": effective,
        "error_code": error_code,
        "error_message_present": bool(entry.get("error_message")),
        "needs_attention": needs_attention,
        "retrying_since": entry.get("retrying_since"),
        "age_s": age,
        "fresh": fresh,
        "auth_anomaly": needs_attention or (error_code in AUTH_ERROR_CODES),
    }


def _read_heartbeats_table(
    state_db: Path,
    *,
    read_at: int,
    stall_s: int,
    tmp_root: str | Path | None,
    copy_small_max_bytes: int | None,
    gate: ProfileGate | None = None,
) -> dict[str, Any]:
    source = f"{state_db}#gateway_heartbeats"
    if not state_db.is_file():
        return envelope(
            "gateway.heartbeats",
            value=None,
            state="unreachable",
            source=source,
            reason="state.db not present; gateway_heartbeats not readable",
            code="E_NOT_FOUND",
            read_at=read_at,
        )
    if tmp_root is None:
        return envelope(
            "gateway.heartbeats",
            value=None,
            state="unknown",
            source=source,
            reason="no tmp_root supplied for SQLite tiers",
            code="E_PARSE",
            read_at=read_at,
        )
    kwargs: dict[str, Any] = {"tmp_root": tmp_root}
    if copy_small_max_bytes is not None:
        kwargs["copy_small_max_bytes"] = copy_small_max_bytes
    with read_db(state_db, **kwargs) as db:
        if not db.ok or db.conn is None:
            return envelope(
                "gateway.heartbeats",
                value=None,
                state=db.state,
                source=source,
                reason=f"{db.reason} (state.db, rung {db.tier})",
                code=db.code or "E_PARSE",
                read_at=read_at,
            )
        if not table_has(db.conn, "gateway_heartbeats"):
            return envelope(
                "gateway.heartbeats",
                value={"rows": [], "table": None},
                state="unknown",
                source=source,
                reason="gateway_heartbeats table absent (feature-detected)",
                code="E_SCHEMA_MISMATCH",
                read_at=read_at,
            )
        cols = ("backend_id", "pid", "started_at", "last_heartbeat", "profile", "host")
        try:
            present = {
                str(row[0])
                for row in db.conn.execute(
                    "SELECT name FROM pragma_table_info('gateway_heartbeats')"
                )
            }
            selected = [col for col in cols if col in present]
            rows = db.conn.execute(
                f"SELECT {', '.join(selected)} FROM gateway_heartbeats"
            ).fetchall()
        except sqlite3.Error as exc:
            return envelope(
                "gateway.heartbeats",
                value=None,
                state="unknown",
                source=source,
                reason=f"gateway_heartbeats query failed: {exc}",
                code="E_PARSE",
                read_at=read_at,
            )

    out: list[dict[str, Any]] = []
    denied = gate.denied_in(state_db.parent) if gate is not None else frozenset()
    for row in rows:
        record = dict(zip(selected, row, strict=False))
        if gate is not None:
            profile = record.get("profile")
            if profile is not None and not gate.allows(profile):
                # Hidden-profile heartbeat rows are dropped before scoring, so they can
                # neither be listed nor move the ok/empty state.
                continue
            if profile is None and gate.mentions_denied(record.get("backend_id"), denied):
                # An unattributed backend whose id still spells a hidden profile is the
                # same disclosure with the label filed off; drop the row rather than emit
                # a placeholder that would confirm the slot exists.
                continue
        stamp = _first_timestamp(record.get("last_heartbeat"))
        age = _age(stamp, read_at)
        out.append(
            {
                "backend_id": record.get("backend_id"),
                "pid": _as_pid(record.get("pid")),
                "profile": record.get("profile"),
                "host": record.get("host"),
                "last_heartbeat": stamp,
                "age_s": age,
                "fresh": age is not None and age <= stall_s,
            }
        )
    return envelope(
        "gateway.heartbeats",
        value={"rows": out, "table": "gateway_heartbeats"},
        state="empty" if not out else "ok",
        source=source,
        reason="zero gateway_heartbeats rows" if not out else "",
        read_at=read_at,
    )


def _topology(
    live_pids: set[int], locks: list[_PidRecord], served: list[str], read_at: int
) -> dict[str, Any]:
    """DESIGN §5.1: one shared live pid => multiplex; distinct pids => multi-gateway."""
    lock_profiles = sorted({lock.profile for lock in locks if lock.profile})
    distinct = sorted(live_pids)
    if not distinct:
        mode = "none"
        reason = "no live gateway pid observed across root gateway.pid and profile locks"
    elif len(distinct) == 1:
        shared = len(lock_profiles) > 1 or len(served) > 1
        mode = "multiplex" if shared else "single"
        reason = (
            f"one live gateway pid {distinct[0]} serves {len(lock_profiles)} profile lock(s) "
            f"and {len(served)} served_profile(s)"
        )
    else:
        mode = "multi-gateway"
        reason = f"{len(distinct)} distinct live gateway pids: {distinct}"
    value = {
        "mode": mode,
        "live_pids": distinct,
        "profile_locks": lock_profiles,
        "served_profiles": served,
        "reason": reason,
    }
    return envelope(
        "gateway.topology",
        value=value,
        state="ok" if distinct else "unknown",
        source="gateway.pid + profiles/*/gateway.lock + gateway_state.json",
        reason="" if distinct else reason,
        code=None if distinct else "E_PARSE",
        read_at=read_at,
    )


def _consensus(
    *,
    views: list[dict[str, Any]],
    heartbeat: dict[str, Any],
    lifecycle: dict[str, Any],
    state: dict[str, Any],
    heartbeats: dict[str, Any],
    read_at: int,
    topology: str,
) -> dict[str, Any]:
    """Per-gateway consensus (DESIGN §5.1, RV-M1 R-B3-2).

    Signals are counted **per gateway pid** and never merged: a gateway is confirmed
    when at least two of its own independent, fresh signals agree. The host is ``ok``
    only if every live gateway reaches that bar — a multi-gateway host is never
    collapsed into one answer, and one healthy gateway never masks a silent one.

    Every gateway's evidence is reported in ``value.per_gateway``
    (``{pid: {verdict, signals, fresh_count}}``), so the failing pid is always visible
    even when the host state is downgraded.
    """
    claims: dict[int, list[str]] = {}

    def claim(pid: int | None, signal_name: str, fresh: bool) -> None:
        # ``fresh`` is decided by the signal itself (envelope state, or the pw
        # alive+start-time verdict for boot artifacts) — never assumed.
        if pid is None or not fresh:
            return
        claims.setdefault(pid, []).append(signal_name)

    for view in views:
        pid = _as_pid(view.get("pid"))
        profile = view.get("profile")
        # Each lock file is a separate writer's attestation, so two profiles behind
        # one pid really are two independent signals.
        claim(
            pid,
            "gateway.pid" if profile is None else f"gateway.lock:{profile}",
            view.get("verdict") == "live",
        )

    heartbeat_value = heartbeat.get("value") or {}
    if isinstance(heartbeat_value, dict):
        claim(
            _as_pid(heartbeat_value.get("pid")),
            "gateway.heartbeat",
            heartbeat["state"] == "ok",
        )

    lifecycle_value = lifecycle.get("value") or {}
    if isinstance(lifecycle_value, dict):
        claim(
            _as_pid(lifecycle_value.get("pid")),
            "gateway.lifecycle",
            lifecycle["state"] == "ok",
        )

    state_value = state.get("value") or {}
    if isinstance(state_value, dict):
        claim(_as_pid(state_value.get("pid")), "gateway.state", state["state"] == "ok")

    heartbeats_value = heartbeats.get("value") or {}
    if isinstance(heartbeats_value, dict):
        for row in heartbeats_value.get("rows", []):
            if isinstance(row, dict) and row.get("fresh"):
                label = row.get("profile") or row.get("pid")
                claim(_as_pid(row.get("pid")), f"gateway.heartbeats:{label}", True)

    live_pids = sorted(
        {pid for pid in (_as_pid(view.get("pid")) for view in views if view.get("alive")) if pid}
    )
    per_gateway: dict[str, dict[str, Any]] = {}
    for pid in live_pids:
        names = sorted(set(claims.get(pid, [])))
        per_gateway[str(pid)] = {
            "verdict": "running" if len(names) >= 2 else "insufficient-signals",
            "signals": names,
            "fresh_count": len(names),
        }

    claimed_pids = sorted(pid for pid in live_pids if per_gateway[str(pid)]["verdict"] == "running")
    value: dict[str, Any] = {
        "state": "running" if live_pids and len(claimed_pids) == len(live_pids) else "unknown",
        "pid": claimed_pids[0] if len(claimed_pids) == 1 and len(live_pids) == 1 else None,
        "signal_count": (
            per_gateway[str(claimed_pids[0])]["fresh_count"] if len(live_pids) == 1 else 0
        ),
        "agreeing_signals": (
            per_gateway[str(claimed_pids[0])]["signals"] if len(live_pids) == 1 else []
        ),
        "topology": topology,
        "claims": {str(key): sorted(set(val)) for key, val in claims.items()},
        "per_gateway": per_gateway,
    }
    source = "gateway liveness signals (per pid, never merged)"

    if value["state"] == "running":
        if len(live_pids) == 1:
            reason = f"pid {live_pids[0]} confirmed by {value['signal_count']} fresh signals"
        else:
            reason = "every live gateway reached consensus: " + ", ".join(
                f"pid {pid}" for pid in live_pids
            )
        return envelope(
            "gateway.consensus",
            value=value,
            state="ok",
            source=source,
            reason=reason,
            read_at=read_at,
        )

    if not live_pids:
        reason = "no live gateway pid carries any liveness signal"
    elif claimed_pids:
        silent = [pid for pid in live_pids if pid not in claimed_pids]
        reason = "consensus is per gateway; pid(s) below two fresh agreeing signals: " + ", ".join(
            f"{pid} ({per_gateway[str(pid)]['fresh_count']} signal(s))" for pid in silent
        )
    else:
        reason = "fewer than two fresh agreeing signals for any live pid: " + ", ".join(
            f"{pid}={per_gateway[str(pid)]['signals']}" for pid in live_pids
        )
    return envelope(
        "gateway.consensus",
        value=value,
        state="unknown",
        source=source,
        reason=reason,
        code="E_PARSE",
        read_at=read_at,
    )


def _load_json(path: Path) -> tuple[dict[str, Any] | None, str]:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None, "file not found"
    except OSError as exc:
        return None, f"unreadable: {exc}"
    except UnicodeDecodeError as exc:
        return None, f"not utf-8: {exc}"
    try:
        data = json.loads(text)
    except ValueError as exc:
        return None, f"invalid JSON: {exc}"
    if not isinstance(data, dict):
        return None, f"expected a JSON object, got {type(data).__name__}"
    return data, ""


def _absent_input(err: str) -> bool:
    """True when ``err`` means the input is simply not there (DESIGN §3.3 E_NOT_FOUND).

    A missing file on a home we were asked to scan is an *input* that should exist, not
    a read-time schema fault, so it is ``unreachable`` + ``E_NOT_FOUND`` (RV-M1 R-B3-3).
    Everything else (unreadable, not utf-8, invalid JSON, wrong shape) stays ``unknown``
    + ``E_PARSE``.
    """
    return err.startswith("file not found")


def parse_timestamp(value: Any) -> float | None:
    """Parse ISO-8601 (naive = UTC) or epoch seconds/milliseconds into epoch seconds."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        if abs(number) > 1e11:  # milliseconds (gateway start_time style)
            number /= 1000.0
        return number
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        try:
            return float(text)
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def _first_timestamp(*values: Any) -> float | None:
    for value in values:
        parsed = parse_timestamp(value)
        if parsed is not None:
            return parsed
    return None


def _age(stamp: float | None, read_at: int) -> int | None:
    if stamp is None:
        return None
    return max(0, int(read_at - stamp))


def _file_age(path: Path, read_at: int | None = None) -> int:
    """Seconds since ``path``'s mtime, measured against the collector's ``read_at``.

    ``read_at`` is threaded through so a replayed snapshot cannot mix clock sources
    (RV-M1 R-B3-7); it defaults to now only for ad-hoc callers.
    """
    now = time.time() if read_at is None else read_at
    try:
        return max(0, int(now - os.stat(path).st_mtime))
    except OSError:
        return 0


def _as_pid(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if 0 < value <= 2**31 - 1 else None
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def _str_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return sorted(str(item) for item in value if isinstance(item, str))


def _scoped_names(value: Any, gate: ProfileGate | None) -> list[str]:
    """``_str_list`` narrowed to the allowlist (no-op when no gate is supplied)."""
    names = _str_list(value)
    if gate is None:
        return names
    return [name for name in names if gate.allows(name)]
