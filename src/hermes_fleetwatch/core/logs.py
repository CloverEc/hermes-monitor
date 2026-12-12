"""Log-based auth/anomaly collection (DESIGN §5.1) — ``auth.json`` is never opened.

The only credential evidence fleetwatch may use is what Hermes itself already wrote:

* platform ``error_code`` values in ``gateway_state.json`` (collected by
  :mod:`hermes_fleetwatch.core.gateway`), and
* the per-profile ``logs/errors.log`` / ``logs/gateway.log`` text.

This module tail-reads those logs (default last 4 MiB), keeps multiline records attached
(the grammar is ``YYYY-MM-DD HH:MM:SS,mmm LEVEL logger: msg`` with untimestamped
continuation lines), filters by a logger allowlist, and classifies auth failures,
transport errors and rate limiting. Fingerprints dedupe by ``(file, sha8(first line))``.

Collection only: no severity policy and no notification thresholds — M2 owns the rules.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Final

from . import envelope
from .config import Config
from .profile_scope import ProfileGate
from .redact import redact_text

__all__ = [
    "DEFAULT_LOGGER_ALLOWLIST",
    "DEFAULT_MAX_BYTES",
    "LOG_CATEGORIES",
    "LogRecord",
    "collect_logs",
    "parse_log_records",
    "read_tail",
]

#: Per-file read cap, measured backwards from EOF (DESIGN §5.1 log tails).
DEFAULT_MAX_BYTES: Final = 4 * 1024 * 1024

#: Bare session/goal/task-id grammar scrubbed from SHARED (root) log samples (Q1b C1):
#: ``t_<8hex>``, ``deleg_<8hex>``, ``YYYYMMDD_HHMMSS_<8hex>`` session ids, and kanban
#: task ids ``kb_<8hex>``/``task_<8hex>``.  Deliberately narrow — it scrubs identifiers,
#: never the log text around them, so fingerprints, counts and the 64 KiB budget do not
#: move.  Per-profile logs are already allowlisted and keep their ids verbatim.
_SHARED_ID_RE: Final = re.compile(
    r"(?<![A-Za-z0-9_])(?:"
    r"deleg_[0-9a-fA-F]{8}"
    r"|t_[0-9a-fA-F]{8}"
    r"|[0-9]{8}_[0-9]{6}_[0-9a-fA-F]{8}"
    r"|(?:kb|task)_[0-9a-fA-F]{8}"
    r")(?![A-Za-z0-9_])"
)
SCRUBBED_ID: Final = "<id:scrubbed>"


def _scrub_shared_ids(text: str, *, enabled: bool) -> str:
    """Rewrite bare id-shaped tokens in a shared-log sample; a no-op when disabled."""
    if not enabled:
        return text
    return _SHARED_ID_RE.sub(SCRUBBED_ID, text)


#: Logger prefixes that can carry gateway/platform/auth signal. ``("*",)`` disables filtering.
DEFAULT_LOGGER_ALLOWLIST: Final[tuple[str, ...]] = (
    "hermes",
    "gateway",
    "agent",
    "plugins",
    "tools",
    "hermes_cli",
)

LOG_CATEGORIES: Final[tuple[str, ...]] = (
    "auth_repeated_failure",
    "transport_error",
    "rate_limit",
)

_RECORD_RE: Final = re.compile(
    r"^(?P<ts>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3})\s+"
    r"(?P<level>[A-Z]+)\s+"
    r"(?:\[[^\]]*\]\s+)?"
    r"(?P<logger>[A-Za-z0-9_.\-]+):\s?"
    r"(?P<msg>.*)$"
)

_TS_FORMAT: Final = "%Y-%m-%d %H:%M:%S,%f"

_AUTH_PATTERNS: Final[tuple[re.Pattern[str], ...]] = (
    re.compile(r"\b(?:401|403)\b"),
    re.compile(r"(?i)\bunauthori[sz]ed\b"),
    re.compile(r"(?i)\b(?:invalid|expired|revoked|missing)[ _-]?(?:api[ _-]?)?token\b"),
    re.compile(r"(?i)\b(?:token|credentials?)[ _-]?(?:expired|invalid|revoked)\b"),
    re.compile(r"(?i)\boauth\b"),
    re.compile(r"(?i)\b(?:authentication|auth) failed\b"),
    re.compile(r"(?i)\btoken_in_use_elsewhere\b"),
    re.compile(r"(?i)\binvalid_grant\b"),
)

_TRANSPORT_PATTERNS: Final[tuple[re.Pattern[str], ...]] = (
    re.compile(r"(?i)\b(?:connect|connection)error\b"),
    re.compile(r"(?i)\bconnect(?:ion)? (?:refused|reset|timed out|failed)\b"),
    re.compile(r"(?i)\btransport (?:error|failure|closed|unavailable)\b"),
    re.compile(r"(?i)\bEOFError\b"),
    re.compile(r"(?i)\bTimeoutError\b"),
)

_RATE_LIMIT_PATTERNS: Final[tuple[re.Pattern[str], ...]] = (
    re.compile(r"\b429\b"),
    re.compile(r"(?i)\brate[ _-]?limit(?:ed|ing)?\b"),
    re.compile(r"(?i)\btoo many requests\b"),
    re.compile(r"(?i)\bflood[ _-]?wait\b"),
)


@dataclass
class LogRecord:
    """One parsed log record (continuation lines folded into ``message``)."""

    path: Path
    profile: str | None
    timestamp: float | None
    ts_raw: str
    level: str
    logger: str
    message: str
    categories: tuple[str, ...] = field(default_factory=tuple)
    fingerprint: str = ""

    @property
    def first_line(self) -> str:
        return self.message.splitlines()[0] if self.message else ""


def collect_logs(
    home: str | Path,
    cfg: Config,
    *,
    now: int | None = None,
    since_s: int = 86_400,
    max_bytes: int = DEFAULT_MAX_BYTES,
    logger_allowlist: Sequence[str] | None = None,
    gate: ProfileGate | None = None,
) -> dict[str, dict[str, Any]]:
    """Tail-read every allowlisted profile log and return ``files`` + ``anomalies``.

    ``gate`` (``sessions.allow_profiles``) is applied at ingestion, in two places:

    * a non-allowlisted profile's ``logs/`` directory is never enumerated or opened —
      it contributes no file row, no byte count and no group;
    * a *shared* root log (``<home>/logs/{errors,gateway}.log``) is filtered line by
      line: any record naming a non-allowlisted profile, or carrying a
      ``profile=<name>`` / ``profiles/<name>/`` attribution outside the allowlist, is
      dropped before classification, counting and sampling.  A dropped line cannot
      move ``occurrence_count`` or a category tally, so aggregates stay within scope.
    """
    import time as _time

    read_at = int(_time.time()) if now is None else int(now)
    root = Path(home)
    gate = ProfileGate.from_config(cfg) if gate is None else gate
    allowlist = DEFAULT_LOGGER_ALLOWLIST if logger_allowlist is None else tuple(logger_allowlist)

    candidates, denied = _log_paths(root, gate)
    file_rows: list[dict[str, Any]] = []
    groups: dict[tuple[str, str], dict[str, Any]] = {}
    since = read_at - max(0, int(since_s))

    for profile, path in candidates:
        row: dict[str, Any] = {
            "profile": profile,
            "path": str(path),
            "exists": path.is_file(),
            "bytes_read": 0,
            "truncated": False,
            "records": 0,
            "matched": 0,
            "error": None,
        }
        if not path.is_file():
            row["error"] = "log file absent"
            file_rows.append(row)
            continue
        try:
            text, bytes_read, truncated = read_tail(path, max_bytes=max_bytes)
        except OSError as exc:
            row["error"] = f"unreadable: {exc}"
            file_rows.append(row)
            continue
        row["bytes_read"] = bytes_read
        row["truncated"] = truncated

        records = parse_log_records(text, path=path, profile=profile)
        if profile is None and denied:
            # Shared root log: drop every record attributable to a hidden profile BEFORE
            # it can be counted, classified or sampled (QA-001).
            records = [record for record in records if not gate.drop_line(record.message, denied)]
        row["records"] = len(records)
        for record in records:
            if record.timestamp is not None and record.timestamp < since:
                continue
            if not _logger_allowed(record.logger, allowlist):
                continue
            categories = classify(record.first_line)
            if not categories:
                continue
            row["matched"] += 1
            record.categories = categories
            record.fingerprint = fingerprint(record)
            key = (str(path), record.fingerprint)
            group = groups.get(key)
            if group is None:
                group = {
                    "file": str(path),
                    "profile": profile,
                    "fingerprint": record.fingerprint,
                    "logger": record.logger,
                    "level": record.level,
                    "categories": sorted(set(categories)),
                    "count": 0,
                    "first_seen": record.timestamp,
                    "last_seen": record.timestamp,
                    "recent_ts": [],
                    "sample": _clip(
                        _scrub_shared_ids(
                            redact_text(record.message),
                            enabled=profile is None and cfg.logs.scrub_shared_ids,
                        )
                    ),
                }
                groups[key] = group
            group["count"] += 1
            group["categories"] = sorted(set(group["categories"]) | set(categories))
            if record.timestamp is not None:
                if group["first_seen"] is None or record.timestamp < group["first_seen"]:
                    group["first_seen"] = record.timestamp
                if group["last_seen"] is None or record.timestamp > group["last_seen"]:
                    group["last_seen"] = record.timestamp
                group["recent_ts"] = (group["recent_ts"] + [record.timestamp])[-5:]
        file_rows.append(row)

    ordered = sorted(
        groups.values(),
        key=lambda group: (group["last_seen"] or 0, group["file"], group["fingerprint"]),
        reverse=True,
    )
    category_counts = {name: 0 for name in LOG_CATEGORIES}
    for group in ordered:
        for name in group["categories"]:
            category_counts[name] = category_counts.get(name, 0) + 1

    present = [row for row in file_rows if row["exists"]]
    readable = [row for row in present if row["error"] is None]
    if not present:
        files_state = "empty"
        files_reason = "no log files present for any profile"
    elif not readable:
        files_state = "unreachable"
        files_reason = "log files present but none could be read"
    else:
        files_state = "ok"
        files_reason = "".join(
            f"{len(present) - len(readable)} log file(s) unreadable"
            if len(readable) < len(present)
            else ""
        )

    anomalies_value = {
        "since_ts": since,
        "categories": category_counts,
        "groups": ordered,
        "occurrence_count": sum(group["count"] for group in ordered),
    }
    if not readable:
        anomalies = envelope(
            "logs.anomalies",
            value=anomalies_value,
            state="unreachable" if present else "empty",
            source="logs/errors.log + logs/gateway.log",
            reason=files_reason if present else "no log files present for any profile",
            code="E_AUTH_DENIED" if present else None,
            read_at=read_at,
        )
    elif not ordered:
        anomalies = envelope(
            "logs.anomalies",
            value=anomalies_value,
            state="empty",
            source="logs/errors.log + logs/gateway.log",
            reason="no auth/transport/rate-limit records in the scanned window",
            read_at=read_at,
        )
    else:
        anomalies = envelope(
            "logs.anomalies",
            value=anomalies_value,
            state="ok",
            source="logs/errors.log + logs/gateway.log",
            reason="",
            read_at=read_at,
        )

    files = envelope(
        "logs.files",
        value=file_rows,
        state=files_state,
        source="logs/errors.log + logs/gateway.log",
        reason=files_reason,
        code="E_AUTH_DENIED" if files_state == "unreachable" else None,
        read_at=read_at,
    )
    return {"files": files, "anomalies": anomalies}


def read_tail(path: Path, *, max_bytes: int = DEFAULT_MAX_BYTES) -> tuple[str, int, bool]:
    """Read at most ``max_bytes`` from the end of ``path``; drop a partial first line."""
    size = path.stat().st_size
    with path.open("rb") as handle:
        if size > max_bytes:
            handle.seek(size - max_bytes)
            raw = handle.read(max_bytes)
            cut = raw.find(b"\n")
            if cut >= 0:
                raw = raw[cut + 1 :]
            truncated = True
        else:
            raw = handle.read()
            truncated = False
    return raw.decode("utf-8", errors="replace"), len(raw), truncated


def parse_log_records(text: str, *, path: Path, profile: str | None = None) -> list[LogRecord]:
    """Parse log text into records, attaching untimestamped continuation lines."""
    records: list[LogRecord] = []
    current: LogRecord | None = None
    for line in text.splitlines():
        match = _RECORD_RE.match(line)
        if match:
            if current is not None:
                records.append(current)
            ts_raw = match.group("ts")
            current = LogRecord(
                path=path,
                profile=profile,
                timestamp=_parse_log_ts(ts_raw),
                ts_raw=ts_raw,
                level=match.group("level"),
                logger=match.group("logger"),
                message=match.group("msg"),
            )
        elif current is not None:
            current.message = f"{current.message}\n{line}" if current.message else line
        # Lines before the first timestamped record are tail-truncation debris.
    if current is not None:
        records.append(current)
    return records


def classify(message: str) -> tuple[str, ...]:
    """Return the matching LOG_CATEGORIES for one record's first line."""
    categories: list[str] = []
    if any(pattern.search(message) for pattern in _AUTH_PATTERNS):
        categories.append("auth_repeated_failure")
    if any(pattern.search(message) for pattern in _RATE_LIMIT_PATTERNS):
        categories.append("rate_limit")
    if any(pattern.search(message) for pattern in _TRANSPORT_PATTERNS):
        categories.append("transport_error")
    return tuple(categories)


def fingerprint(record: LogRecord) -> str:
    """Stable dedupe key: sha256 of the normalized first line, first 8 hex chars."""
    basis = re.sub(r"\b\d+\.\d+\b", "#", record.first_line).strip()
    return hashlib.sha256(basis.encode("utf-8", errors="replace")).hexdigest()[:8]


def _log_paths(
    root: Path, gate: ProfileGate
) -> tuple[list[tuple[str | None, Path]], frozenset[str]]:
    """Candidate log files plus the names on disk this gate must not touch."""
    candidates: list[tuple[str | None, Path]] = [
        (None, root / "logs" / "errors.log"),
        (None, root / "logs" / "gateway.log"),
    ]
    profiles_dir = root / "profiles"
    try:
        entries = sorted(profiles_dir.iterdir(), key=lambda item: item.name)
    except OSError:
        entries = []
    discovered = [
        entry.name for entry in entries if entry.is_dir() and not entry.name.endswith(".deleted")
    ]
    denied = gate.denied(discovered)
    for entry in entries:
        if not entry.is_dir() or entry.name.endswith(".deleted"):
            continue
        if entry.name in denied:
            # Never open a hidden profile's log directory.
            continue
        candidates.append((entry.name, entry / "logs" / "errors.log"))
        candidates.append((entry.name, entry / "logs" / "gateway.log"))
    return candidates, denied


def _logger_allowed(logger: str, allowlist: Iterable[str]) -> bool:
    names = tuple(allowlist)
    if not names or "*" in names:
        return True
    return any(logger == name or logger.startswith(name + ".") for name in names)


def _parse_log_ts(raw: str) -> float | None:
    try:
        parsed = datetime.strptime(raw, _TS_FORMAT)
    except ValueError:
        return None
    return parsed.astimezone().timestamp()


def _clip(text: str, limit: int = 500) -> str:
    text = text.strip()
    return text if len(text) <= limit else text[:limit] + "…"
