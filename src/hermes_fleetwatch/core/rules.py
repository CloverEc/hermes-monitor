"""M2a rule engine: N1–N4 verdicts over collected M1 envelopes (DESIGN §5.4/§5.7/§5.8).

Rules are **pure**: they never read the filesystem, never spawn a process and never
re-derive facts a collector already reported. Every verdict cites the envelope path and
the value it was derived from. Missing, stale or unreadable signals produce
``insufficient_evidence`` — never ``ok`` (DESIGN §3.2/§4.1).

The four detectors and their rules:

``N1`` unresponsive worker   ``worker_stalled``, ``claim_expired``, ``continuation_hung``
``N2`` wait deadlines        ``goal_stalled``, ``loop_stalled``, ``wait_barrier_expired``,
                            ``ticker_silent``
``N3`` dispatch guard        ``unintended_worker``, ``unauthorized_claim``,
                            ``auto_decompose_churn``
``N4`` worktree integrity    ``worktree_orphan``, ``worktree_lost``,
                            ``worktree_abnormal_cleanup``, ``worktree_registry_stale``
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Final

from .config import ThresholdsCfg
from .dispatch_guard import DRIFT_KEYS, RETENTION_KEY
from .evidence import join

__all__ = [
    "FINDING_SCHEMA_VERSION",
    "LIFECYCLE_STATUSES",
    "RULE_COVERAGE",
    "Finding",
    "annotate_lifecycle",
    "detect_n1",
    "detect_n2",
    "detect_n3",
    "detect_n4",
    "evaluate_findings",
    "observed_window",
    "suppress_duplicate_liveness",
]

#: Version of the finding-record contract. ``2`` = the M3.1c lifecycle fields (``status``,
#: ``first_observed_ts``, ``last_observed_ts``) are required members of the shape, so a
#: consumer that sees 2 may depend on the ``state`` -> ``status`` mapping instead of
#: probing for keys. This is *not* the envelope/snapshot ``SCHEMA_VERSION`` (still 1).
FINDING_SCHEMA_VERSION: Final = 2

CLAIMABLE_STATUSES: Final = frozenset({"triage", "todo", "scheduled", "ready"})
ACTIVE_GOAL_STATUSES: Final = frozenset({"running", "active"})
LIVE_TASK_STATUSES: Final = frozenset({"running", "review"})
# ``worktree_abnormal_cleanup``: a dir vanishing under a terminal task is a healthy gc.
TERMINAL_TASK_STATUSES: Final = frozenset(
    {"done", "archived", "completed", "cancelled", "canceled"}
)

_SEVERITY_RANK: Final = {"info": 0, "warning": 1, "error": 2, "critical": 3}
_STATE_RANK: Final = {"ok": 0, "insufficient_evidence": 1, "firing": 2}

#: M3.1c (FM-31c) lifecycle vocabulary: is the condition true *now*, provably cleared,
#: or unprovable? Derived per poll from the cited evidence only. There is deliberately no
#: store: remembering a finding across polls would make the monitor write state.
LIFECYCLE_STATUSES: Final = ("ongoing", "resolved", "indeterminate")

#: Envelope states under which *absence of the condition* is trustworthy: the section was
#: read and either had data (``ok``) or was demonstrably empty (``empty``). Any other state
#: — or an envelope that is missing entirely — means coverage cannot be established.
_TRUSTED_COVERAGE: Final = frozenset({"ok", "empty"})

#: rule -> the collector signals whose coverage gates a ``resolved`` verdict (M3.1c).
#: ``boards.<signal>`` means "the finding's own board"; bare names name a section envelope.
#: A rule missing here never reports ``resolved``: without a declared contract an ``ok``
#: verdict is only ``indeterminate``. ``tests/test_finding_lifecycle.py`` pins this table
#: against every ``rule="..."`` literal in this module.
RULE_COVERAGE: Final[dict[str, tuple[str, ...]]] = {
    # N1
    "worker_stalled": ("boards.tasks", "dispatch_guard.worker_processes"),
    "claim_expired": ("boards.tasks",),
    "claim_overdue": ("boards.tasks",),
    "continuation_stalled": ("goals",),
    # N2
    "goal_stalled": ("goals",),
    "wait_barrier_expired": ("goals",),
    "goal_resume_failed": ("goals", "profiles"),
    "loop_stalled": ("loops",),
    "loop_exhausted": ("loops",),
    "ticker_silent": ("cron",),
    "scheduler_alive": ("cron",),
    "scheduler_firing": ("cron",),
    "job_outcomes": ("cron",),
    # N3
    "stuck_in_blocked": ("boards.tasks",),
    "reclaim_storm": ("boards.events",),
    "spawn_failed": ("boards.events",),
    "unintended_worker": ("boards.tasks", "dispatch_guard.worker_processes"),
    "unauthorized_claim": ("dispatch_guard.claim_without_assign",),
    "auto_decompose_churn": ("dispatch_guard.auto_decompose",),
    "config_drift": ("dispatch_guard.config_drift",),
    # N4
    "worktree_orphan": ("worktrees",),
    "worktree_lost": ("worktrees",),
    "worktree_abnormal_cleanup": ("worktrees",),
    "worktree_registry_stale": ("worktrees",),
}


@dataclass(frozen=True)
class Finding:
    """One detector verdict with cited evidence (DESIGN §3.2 discipline)."""

    detector: str
    rule: str
    severity: str
    state: str
    node: str
    board: str | None
    profile: str | None
    subject: str
    evidence: tuple[dict[str, Any], ...]
    first_seen: int
    last_seen: int
    reason: str
    finding_id: str = ""
    #: M3.1c lifecycle status: ``ongoing`` | ``resolved`` | ``indeterminate``. Defaults to
    #: the conservative verdict so a Finding built outside :func:`evaluate_findings` never
    #: claims to be current.
    status: str = "indeterminate"
    #: First/last instant **the cited evidence itself** carries, in epoch seconds. ``None``
    #: when no cited field is a timestamp: the monitor never estimates one (M3.1c).
    first_observed_ts: int | None = None
    last_observed_ts: int | None = None
    #: Other verdicts about the same subject that this one overlaps with, as
    #: ``finding_id`` references (m2d-03: ``ticker_silent`` <-> ``scheduler_alive``).
    related_finding: tuple[str, ...] = ()
    schema_version: int = FINDING_SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "finding_id": self.finding_id,
            "detector": self.detector,
            "rule": self.rule,
            "severity": self.severity,
            "state": self.state,
            "node": self.node,
            "board": self.board,
            "profile": self.profile,
            "subject": self.subject,
            "evidence": list(self.evidence),
            "first_seen": self.first_seen,
            "last_seen": self.last_seen,
            "status": self.status,
            "first_observed_ts": self.first_observed_ts,
            "last_observed_ts": self.last_observed_ts,
            "reason": self.reason,
            "related_finding": list(self.related_finding),
        }


def _stable_id(
    detector: str, rule: str, node: str, board: str | None, profile: str | None, subject: str
) -> str:
    payload = json.dumps([detector, rule, node, board, profile, subject], separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _finding(
    *,
    detector: str,
    rule: str,
    severity: str,
    state: str,
    node: str,
    board: str | None = None,
    profile: str | None = None,
    subject: str,
    evidence: list[tuple[str, Any]],
    reason: str,
    now: int,
) -> Finding:
    return Finding(
        detector=detector,
        rule=rule,
        severity=severity,
        state=state,
        node=node,
        board=board,
        profile=profile,
        subject=subject,
        evidence=tuple({"path": path, "value": value} for path, value in evidence),
        first_seen=now,
        last_seen=now,
        reason=reason,
        finding_id=_stable_id(detector, rule, node, board, profile, subject),
    )


def _dedupe(findings: list[Finding]) -> list[Finding]:
    """Merge findings with the same stable id; keep the worst state/severity."""
    merged: dict[str, Finding] = {}
    for item in findings:
        current = merged.get(item.finding_id)
        if current is None:
            merged[item.finding_id] = item
            continue
        evidence = list(current.evidence)
        seen = {entry["path"] for entry in evidence}
        evidence.extend(entry for entry in item.evidence if entry["path"] not in seen)
        keep = current
        if (_STATE_RANK[item.state], _SEVERITY_RANK[item.severity]) > (
            _STATE_RANK[current.state],
            _SEVERITY_RANK[current.severity],
        ):
            keep = item
        merged[item.finding_id] = Finding(
            detector=keep.detector,
            rule=keep.rule,
            severity=max([current.severity, item.severity], key=_SEVERITY_RANK.__getitem__),
            state=max([current.state, item.state], key=_STATE_RANK.__getitem__),
            node=keep.node,
            board=keep.board,
            profile=keep.profile,
            subject=keep.subject,
            evidence=tuple(evidence),
            first_seen=min([current.first_seen, item.first_seen]),
            last_seen=max([current.last_seen, item.last_seen]),
            status=keep.status,
            first_observed_ts=_earliest([current.first_observed_ts, item.first_observed_ts]),
            last_observed_ts=_latest([current.last_observed_ts, item.last_observed_ts]),
            reason=keep.reason,
            finding_id=keep.finding_id,
        )
    return sorted(merged.values(), key=lambda item: (item.detector, item.board or "", item.subject))


def _value(envelope: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(envelope, dict) or envelope.get("state") not in ("ok", "empty"):
        return None
    value = envelope.get("value")
    return value if isinstance(value, dict) else None


def _rows(envelope: dict[str, Any] | None) -> list[dict[str, Any]] | None:
    value = _value(envelope)
    if value is None:
        return None
    rows = value.get("rows")
    return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else None


def _list_rows(envelope: dict[str, Any] | None) -> list[dict[str, Any]] | None:
    """Rows stored as the envelope's ``value`` list (e.g. ``task_workspaces``)."""
    if not isinstance(envelope, dict) or envelope.get("state") not in ("ok", "empty"):
        return None
    value = envelope.get("value")
    return [row for row in value if isinstance(row, dict)] if isinstance(value, list) else None


def _unreadable(envelope: dict[str, Any] | None) -> bool:
    return not isinstance(envelope, dict) or envelope.get("state") in ("unreachable", "unknown")


def _board_tasks(boards: dict[str, dict[str, Any]], slug: str) -> dict[str, Any] | None:
    board = boards.get(slug)
    return board.get("tasks") if isinstance(board, dict) else None


def _task_rows(
    boards: dict[str, dict[str, Any]],
    task_rows: dict[str, list[dict[str, Any]]] | None,
) -> dict[str, list[dict[str, Any]]]:
    if task_rows is not None:
        return task_rows
    out: dict[str, list[dict[str, Any]]] = {}
    for slug in boards:
        rows = _rows(_board_tasks(boards, slug))
        out[slug] = rows or []
    return out


def _age(value: Any, now: int) -> int | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return max(0, int(now - value))
    return None


def _int(value: Any) -> int:
    """Coerce a possibly-missing numeric field to a non-negative int (0 when unusable)."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return max(0, int(value))
    return 0


# --- M3.1c lifecycle derivation (FM-31c) ---------------------------------------------
#
# Everything below is derived *per poll* from the evidence a verdict already cites plus the
# section envelopes the rules were handed. Nothing is remembered between polls: the monitor
# stays read-only (no store under HERMES_HOME), so "history" here means the observation
# window the cited collector rows themselves carry, never a diff against a previous run.

#: Evidence keys that already hold an absolute epoch in seconds. Matched by *name* only: a
#: bare number is never guessed to be a timestamp and unknown keys are ignored.
_ABS_TS_KEYS: Final = frozenset(
    {
        "last_heartbeat_at",
        "claim_expires",
        "created_at",
        "started_at",
        "completed_at",
        "ended_at",
        "last_turn_at",
        "last_tick_at",
        "next_due_at",
        "waiting_since",
        "waiting_until",
    }
)

#: Evidence keys that hold an age in seconds relative to the poll clock. ``now - age`` is
#: arithmetic on collector data (``state.py`` precomputes every ``*_age_s`` field against
#: its own clock), not an estimate.
_AGE_TS_KEYS: Final = frozenset(
    {
        "content_age_s",
        "last_turn_age_s",
        "waiting_until_age_s",
        "next_due_age_s",
        "next_run_age_s",
        "age_s",
    }
)

#: Epochs before 2000-01-01 are sentinels/placeholders, not observations.
_MIN_TS: Final = 946_684_800


def _earliest(stamps: Sequence[int | None]) -> int | None:
    present = [stamp for stamp in stamps if stamp is not None]
    return min(present) if present else None


def _latest(stamps: Sequence[int | None]) -> int | None:
    present = [stamp for stamp in stamps if stamp is not None]
    return max(present) if present else None


def _stamp_of(key: str | None, value: Any, now: int) -> int | None:
    """Absolute instant one evidence field denotes, or ``None`` when it is not a clock."""
    if key is None or not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    if key in _ABS_TS_KEYS:
        return int(value)
    if key in _AGE_TS_KEYS:
        return int(now - max(0.0, float(value)))
    return None


def _collect_stamps(
    value: Any, now: int, out: set[int], key: str | None = None, depth: int = 0
) -> None:
    """Walk a cited evidence value for timestamp-carrying fields (bounded depth)."""
    if depth > 4:
        return
    if isinstance(value, dict):
        for child_key, child in value.items():
            _collect_stamps(child, now, out, str(child_key), depth + 1)
    elif isinstance(value, list):
        for child in value[:20]:
            _collect_stamps(child, now, out, None, depth + 1)
    else:
        stamp = _stamp_of(key, value, now)
        if stamp is not None:
            out.add(stamp)


def _leaf_key(path: str) -> str:
    return path.rpartition(".")[2].partition("[")[0]


def observed_window(
    evidence: Sequence[dict[str, Any]], *, now: int
) -> tuple[int | None, int | None]:
    """``(first, last)`` instant the cited evidence carries — ``(None, None)`` if unsourced.

    Only fields the collectors already emit are read: log/kanban/goal/loop/cron rows and the
    precomputed ``*_age_s`` ages. A deadline in the future is not an observation and a
    sentinel epoch is not a clock, so both are dropped instead of clamped: when nothing
    survives, the window stays null (never estimated).
    """
    stamps: set[int] = set()
    for entry in evidence:
        if not isinstance(entry, dict):
            continue
        path = entry.get("path")
        value = entry.get("value")
        stamp = _stamp_of(_leaf_key(path) if isinstance(path, str) else None, value, now)
        if stamp is not None:
            stamps.add(stamp)
        _collect_stamps(value, now, stamps)
    usable = sorted(stamp for stamp in stamps if _MIN_TS <= stamp <= now)
    if not usable:
        return None, None
    return usable[0], usable[-1]


def _coverage_envelopes(
    rule: str, board: str | None, sections: Mapping[str, Any]
) -> list[Any] | None:
    """Envelopes a rule's coverage contract names, or ``None`` when unresolvable."""
    refs = RULE_COVERAGE.get(rule)
    if not refs:
        return None
    envelopes: list[Any] = []
    for ref in refs:
        section, _, signal = ref.partition(".")
        if section == "boards":
            known = sections.get("boards")
            if not isinstance(known, dict):
                return None
            slugs = [board] if board is not None else sorted(known)
            if not slugs:
                return None
            for slug in slugs:
                node = known.get(slug)
                if not isinstance(node, dict):
                    return None
                envelopes.append(node.get(signal or "tasks"))
        elif signal:
            parent = sections.get(section)
            if not isinstance(parent, dict):
                return None
            envelopes.append(parent.get(signal))
        else:
            envelopes.append(sections.get(section))
    return envelopes


def _coverage_ok(finding: Finding, sections: Mapping[str, Any]) -> bool:
    """True when every feeding signal reports ``ok``/``empty`` *and* read all its sources.

    ``excluded_sources > 0`` means the collector returned a value over a subset of its
    inputs (an unreadable ``state.db``, an unlistable cron dir). The state vocabulary is
    unchanged — the envelope is still ``ok`` — but absence proved on a subset is not
    absence, so the lifecycle gate treats that envelope as untrusted (F4, issue #11).
    """
    envelopes = _coverage_envelopes(finding.rule, finding.board, sections)
    if not envelopes:
        return False
    return all(
        isinstance(envelope, dict)
        and envelope.get("state") in _TRUSTED_COVERAGE
        and not envelope.get("excluded_sources")
        for envelope in envelopes
    )


def annotate_lifecycle(
    findings: Sequence[Finding],
    *,
    now: int,
    boards: dict[str, dict[str, Any]] | None = None,
    goals: dict[str, Any] | None = None,
    loops: dict[str, Any] | None = None,
    cron: dict[str, Any] | None = None,
    dispatch_guard: dict[str, Any] | None = None,
    worktrees: dict[str, Any] | None = None,
    profiles: dict[str, Any] | None = None,
) -> list[Finding]:
    """Attach the M3.1c lifecycle status and evidence-derived observation window.

    ``ongoing``      the rule's condition evaluates true now (a ``firing`` verdict).
    ``resolved``     condition false now (``ok``) **and** every feeding signal reports
                     ``ok``/``empty`` coverage without excluding any of its sources, so the
                     absence is trustworthy.
    ``indeterminate`` anything else: a feeding signal is ``unreachable``/``unknown``/stale or
                     missing, it excluded an unreadable source (``excluded_sources``), the
                     verdict itself is ``insufficient_evidence``, or the rule has no declared
                     coverage contract (``RULE_COVERAGE``).

    An ``ok`` verdict is therefore never upgraded to ``resolved`` on partial coverage, and
    no verdict is ever dropped: resolved rows stay in the list.
    """
    sections: dict[str, Any] = {
        "boards": boards or {},
        "goals": goals,
        "loops": loops,
        "cron": cron,
        "dispatch_guard": dispatch_guard,
        "worktrees": worktrees,
        "profiles": profiles,
    }
    annotated: list[Finding] = []
    for finding in findings:
        first_observed_ts, last_observed_ts = observed_window(finding.evidence, now=now)
        if finding.state == "firing":
            status = "ongoing"
        elif finding.state == "ok" and _coverage_ok(finding, sections):
            status = "resolved"
        else:
            status = "indeterminate"
        annotated.append(
            replace(
                finding,
                status=status,
                first_observed_ts=first_observed_ts,
                last_observed_ts=last_observed_ts,
            )
        )
    return annotated


#: DESIGN §4.1 aggressive matrix [RV-M2 M2-M5]: under ``thresholds.aggressive`` the
#: heartbeat/claim windows shrink to the dispatcher's own aggressive stale-heartbeat
#: gap (``kanban_db_dispatch._STALE_HEARTBEAT_GAP_SECONDS`` is 3600 s normally and
#: 180 s only when the dispatcher runs aggressive).
AGGRESSIVE_STALE_HEARTBEAT_S: Final = 180
#: DESIGN §5.7: block kinds that legitimately park a task until a human/peer acts, so
#: their age must never read as "stuck".
AWAITING_BLOCK_KINDS: Final = frozenset({"needs_input", "dependency", "waiting", "peer"})
#: DESIGN §5.8 [RV-M2]: kanban `done` retention before a workspace reads as orphan.
#: Default matches upstream `kanban.done_sub_retention_days` (30; verified 2026-12-09 in
#: `hermes_cli/config_defaults.py` and `gateway/kanban_watchers_common.py`, which fails
#: safe to 30). A board may override it per board.json.
DONE_RETENTION_DAYS: Final = 30


def _heartbeat_stale_s(thresholds: ThresholdsCfg) -> int:
    """Effective claim-heartbeat staleness window (§4.1 aggressive override)."""
    return AGGRESSIVE_STALE_HEARTBEAT_S if thresholds.aggressive else thresholds.heartbeat_stale_s


def _claim_stale_s(thresholds: ThresholdsCfg) -> int:
    """Effective dispatcher claim-staleness window (§4.1 aggressive override)."""
    return AGGRESSIVE_STALE_HEARTBEAT_S if thresholds.aggressive else thresholds.claim_stale_s


def _profile_active(profiles: dict[str, Any] | None, profile: str | None) -> dict[str, Any] | None:
    """Return one profile's active-session set (ids/age/row index) or ``None`` if unknown."""

    if not profiles or profile is None:
        return None
    value = _value(profiles)
    rows = value.get("profiles") if isinstance(value, dict) else None
    if not isinstance(rows, list):
        return None
    for index, row in enumerate(rows):
        if not isinstance(row, dict) or row.get("name") != profile:
            continue
        sessions = row.get("active_sessions")
        if not isinstance(sessions, dict) or sessions.get("error"):
            return None
        ids = sessions.get("session_ids")
        if not isinstance(ids, list):
            return None
        return {
            "ids": {str(item) for item in ids},
            "age_s": sessions.get("age_s"),
            "activity": sessions.get("activity"),
            "index": index,
        }
    return None


# --- N1: unresponsive workers -------------------------------------------------------


def detect_n1(
    *,
    node: str,
    boards: dict[str, dict[str, Any]],
    dispatch_guard: dict[str, Any],
    goals: dict[str, Any],
    thresholds: ThresholdsCfg,
    now: int,
    task_rows: dict[str, list[dict[str, Any]]] | None = None,
    profiles: dict[str, Any] | None = None,
) -> list[Finding]:
    """Stalled/dead workers, expired claims and stalled goal continuations."""
    findings: list[Finding] = []
    by_board = _task_rows(boards, task_rows)
    worker_env = dispatch_guard.get("worker_processes")
    worker_value = _value(worker_env)
    workers = worker_value.get("workers", []) if worker_value else []

    for worker_index, worker in enumerate(workers if isinstance(workers, list) else []):
        if not isinstance(worker, dict):
            continue
        slug = str(worker.get("board") or "")
        pid = worker.get("pid")
        subject = f"pid:{pid}"
        tasks_env = _board_tasks(boards, slug)
        if _unreadable(tasks_env):
            findings.append(
                _finding(
                    detector="N1",
                    rule="worker_stalled",
                    severity="error",
                    state="insufficient_evidence",
                    node=node,
                    board=slug or None,
                    subject=subject,
                    evidence=[
                        (
                            f"boards.{slug}.tasks.state",
                            tasks_env.get("state") if tasks_env else None,
                        ),
                        (
                            f"dispatch_guard.worker_processes.value.workers[{worker_index}]",
                            worker,
                        ),
                    ],
                    reason=(
                        "board claims are unreachable/stale: host state unknown, so worker "
                        "liveness is not judged (DESIGN §4.1)"
                    ),
                    now=now,
                )
            )
            continue
        heartbeat_age = _age(worker.get("last_heartbeat_at"), now)
        if heartbeat_age is None:
            findings.append(
                _finding(
                    detector="N1",
                    rule="worker_stalled",
                    severity="error",
                    state="insufficient_evidence",
                    node=node,
                    board=slug or None,
                    subject=subject,
                    evidence=[
                        (
                            f"dispatch_guard.worker_processes.value.workers[{worker_index}]",
                            worker,
                        ),
                    ],
                    reason="last_heartbeat_at missing: staleness cannot be computed",
                    now=now,
                )
            )
            continue
        alive = worker.get("alive") is True
        stale = heartbeat_age > _heartbeat_stale_s(thresholds)
        if not thresholds.worker_pid_trust:
            # §6.4: pid probe is untrusted (e.g. containers share a pid NS) so only the
            # heartbeat decides; an alive=False probe is not evidence of death.
            if stale:
                state, reason = "firing", "claim heartbeat older than heartbeat_stale_s"
            else:
                state, reason = "ok", ""
        elif alive and not stale:
            state, reason = "ok", ""
        elif stale and not alive:
            state, reason = "firing", "worker pid not alive and claim heartbeat stale"
        elif stale:
            state, reason = "firing", "claim heartbeat older than heartbeat_stale_s"
        else:
            state, reason = (
                "insufficient_evidence",
                "pid probe says not alive while heartbeat is fresh: contradictory signals",
            )
        findings.append(
            _finding(
                detector="N1",
                rule="worker_stalled",
                severity="error",
                state=state,
                node=node,
                board=slug or None,
                subject=subject,
                evidence=[
                    (
                        f"dispatch_guard.worker_processes.value.workers[{worker_index}].alive",
                        alive,
                    ),
                    (
                        "dispatch_guard.worker_processes.value"
                        f".workers[{worker_index}].last_heartbeat_at",
                        worker.get("last_heartbeat_at"),
                    ),
                ],
                reason=reason,
                now=now,
            )
        )

    for slug, rows in by_board.items():
        for row_index, row in enumerate(rows):
            task_id = str(row.get("id") or "")
            expires = row.get("claim_expires")
            if not isinstance(expires, (int, float)) or isinstance(expires, bool):
                continue
            if str(row.get("status") or "") not in LIVE_TASK_STATUSES:
                continue
            expired = int(now - expires)
            findings.append(
                _finding(
                    detector="N1",
                    rule="claim_expired",
                    severity="warning",
                    state="firing" if expired > 0 else "ok",
                    node=node,
                    board=slug,
                    subject=f"task:{task_id}",
                    evidence=[
                        (
                            f"boards.{slug}.tasks.value.rows[{row_index}].claim_expires",
                            expires,
                        ),
                    ],
                    reason=(
                        "claim_expires is in the past; the claim is reclaimable"
                        if expired > 0
                        else ""
                    ),
                    now=now,
                )
            )

    claim_window = _claim_stale_s(thresholds)
    for slug, rows in by_board.items():
        for index, row in enumerate(rows):
            if str(row.get("status") or "") not in LIVE_TASK_STATUSES:
                continue
            if not row.get("claim_lock"):
                continue
            heartbeat_age = _age(row.get("last_heartbeat_at"), now)
            if heartbeat_age is None:
                continue  # missing heartbeat: worker_stalled already reports insufficient
            findings.append(
                _finding(
                    detector="N1",
                    rule="claim_overdue",
                    severity="warning",
                    state="firing" if heartbeat_age > claim_window else "ok",
                    node=node,
                    board=slug,
                    subject=f"task:{row.get('id')}",
                    evidence=[
                        (
                            f"boards.{slug}.tasks.value.rows[{index}].last_heartbeat_at",
                            row.get("last_heartbeat_at"),
                        ),
                        (
                            f"boards.{slug}.tasks.value.rows[{index}].claim_lock",
                            row.get("claim_lock"),
                        ),
                    ],
                    reason=(
                        "claim heartbeat older than the claim-staleness window; the dispatcher "
                        "may reclaim this claim (DESIGN §4.1)"
                        if heartbeat_age > claim_window
                        else ""
                    ),
                    now=now,
                )
            )

    goal_rows = _rows(goals)
    if _unreadable(goals):
        findings.append(
            _finding(
                detector="N1",
                rule="continuation_stalled",
                severity="error",
                state="insufficient_evidence",
                node=node,
                subject="goals",
                evidence=[("goals.state", goals.get("state"))],
                reason="goal state is unreachable/unknown: continuation progress is not judged",
                now=now,
            )
        )
    elif goal_rows is not None:
        for goal_index, row in enumerate(goal_rows):
            if str(row.get("status") or "") not in ACTIVE_GOAL_STATUSES:
                continue
            age = row.get("last_turn_age_s")
            profile = row.get("profile")
            evidence = [
                (f"goals.value.rows[{goal_index}].last_turn_age_s", age),
                (f"goals.value.rows[{goal_index}].session_id", row.get("session_id")),
                (f"goals.value.rows[{goal_index}].last_verdict", row.get("last_verdict")),
            ]
            if not isinstance(age, int):
                active = None
                state = "insufficient_evidence"
                reason = "last_turn_age_s missing: continuation stall cannot be judged"
            elif age <= thresholds.goal_stall_s:
                active = None
                state, reason = "ok", ""
            else:
                active = _profile_active(profiles, profile)
                if active is None:
                    state, reason = (
                        "insufficient_evidence",
                        "profile active-session set unreadable: cannot tell whether the stalled "
                        "session was resumed (DESIGN §5.4)",
                    )
                elif str(row.get("session_id") or "") in active["ids"]:
                    state, reason = "ok", ""
                elif active["age_s"] is None or active["age_s"] > thresholds.goal_stall_s:
                    state, reason = (
                        "firing",
                        "goal stalled, its session is absent from the profile's active set and "
                        "profile activity is equally old (DESIGN §5.4 continuation_stalled)",
                    )
                else:
                    state, reason = "ok", ""
            if profile is not None:
                index = active["index"] if active is not None else 0
                evidence.append(
                    (
                        f"profiles.profiles.value.profiles[{index}].active_sessions.session_ids",
                        sorted(active["ids"]) if active is not None else None,
                    )
                )
            findings.append(
                _finding(
                    detector="N1",
                    rule="continuation_stalled",
                    severity="error",
                    state=state,
                    node=node,
                    profile=profile,
                    subject=str(row.get("key") or "goal:?"),
                    evidence=evidence,
                    reason=reason,
                    now=now,
                )
            )
    return _dedupe(findings)


# --- N2: goal / loop / barrier / ticker deadlines -----------------------------------


def detect_n2(
    *,
    node: str,
    goals: dict[str, Any],
    loops: dict[str, Any],
    cron: dict[str, Any],
    thresholds: ThresholdsCfg,
    now: int,
    boards: dict[str, dict[str, Any]] | None = None,
    task_rows: dict[str, list[dict[str, Any]]] | None = None,
    profiles: dict[str, Any] | None = None,
    poll_interval_s: int = 60,
) -> list[Finding]:
    """Goal/loop stall, barrier expiry, resume failures, blocked staleness and cron."""
    findings: list[Finding] = []

    goal_rows = _rows(goals)
    if _unreadable(goals):
        findings.append(
            _finding(
                detector="N2",
                rule="goal_stalled",
                severity="error",
                state="insufficient_evidence",
                node=node,
                subject="goals",
                evidence=[("goals.state", goals.get("state"))],
                reason="goal state is unreachable/unknown: deadlines are not judged",
                now=now,
            )
        )
    elif goal_rows is not None:
        for goal_index, row in enumerate(goal_rows):
            status = str(row.get("status") or "")
            subject = str(row.get("key") or "goal:?")
            if status in ACTIVE_GOAL_STATUSES:
                age = row.get("last_turn_age_s")
                if not isinstance(age, int):
                    state, reason = (
                        "insufficient_evidence",
                        "last_turn_age_s missing: goal stall cannot be judged",
                    )
                elif age > thresholds.goal_stall_s:
                    state, reason = "firing", "active goal has not taken a turn within goal_stall_s"
                else:
                    state, reason = "ok", ""
                findings.append(
                    _finding(
                        detector="N2",
                        rule="goal_stalled",
                        severity="warning",
                        state=state,
                        node=node,
                        profile=row.get("profile"),
                        subject=subject,
                        evidence=[
                            (f"goals.value.rows[{goal_index}].status", status),
                            (f"goals.value.rows[{goal_index}].last_turn_age_s", age),
                        ],
                        reason=reason,
                        now=now,
                    )
                )
            waiting_until = row.get("waiting_until")
            if status == "waiting":
                overdue = row.get("waiting_until_age_s")
                if (
                    not isinstance(waiting_until, (int, float))
                    or isinstance(waiting_until, bool)
                    or waiting_until <= 0
                    or not isinstance(overdue, int)
                ):
                    state = "insufficient_evidence"
                    reason = "waiting_until missing: barrier deadline cannot be judged"
                    severity = "warning"
                elif overdue > thresholds.barrier_wait_s:
                    state, severity = "firing", "error"
                    reason = "wait barrier overdue beyond _MAX_BARRIER_WAIT_S (DESIGN §5.4)"
                elif overdue > thresholds.barrier_grace_s:
                    state, severity = "firing", "warning"
                    reason = "waiting_until past its grace window"
                else:
                    state, severity, reason = "ok", "warning", ""
                findings.append(
                    _finding(
                        detector="N2",
                        rule="wait_barrier_expired",
                        severity=severity,
                        state=state,
                        node=node,
                        profile=row.get("profile"),
                        subject=subject,
                        evidence=[
                            (f"goals.value.rows[{goal_index}].waiting_until_age_s", overdue),
                        ],
                        reason=reason,
                        now=now,
                    )
                )

                # N2b (DESIGN §5.4): the barrier expired but the goal never resumed.
                grace = max(1, thresholds.resume_grace_polls) * max(1, poll_interval_s)
                parse_failures = _int(row.get("consecutive_parse_failures")) + _int(
                    row.get("consecutive_transport_failures")
                )
                last_turn_age = row.get("last_turn_age_s")
                judge_broken = parse_failures >= max(1, thresholds.failure_limit)
                no_meta_change = isinstance(last_turn_age, int) and last_turn_age > grace
                if isinstance(overdue, int) and overdue > 0 and (judge_broken or no_meta_change):
                    active = _profile_active(profiles, row.get("profile"))
                    if judge_broken:
                        state = "firing"
                        reason = (
                            "wait barrier expired and the goal judge has consecutive failures "
                            ">= failure_limit, so resumption is broken"
                        )
                    elif active is None:
                        state = "insufficient_evidence"
                        reason = (
                            "barrier expired but profile activity is unreadable, so resume "
                            "failure cannot be corroborated (DESIGN §5.4 goal_resume_failed)"
                        )
                    elif active["age_s"] is None or active["age_s"] > grace:
                        state = "firing"
                        reason = (
                            "wait barrier expired and the goal took no turn within "
                            "resume_grace_polls polls; profile activity is equally quiet"
                        )
                    else:
                        state, reason = "ok", ""
                    # m2c-08: emit the ok verdict too. Omitting it made a live document
                    # indistinguishable from "rule never ran", which is exactly how the
                    # m2c-01 wrapper bug stayed invisible in production.
                    findings.append(
                        _finding(
                            detector="N2b",
                            rule="goal_resume_failed",
                            severity="error",
                            state=state,
                            node=node,
                            profile=row.get("profile"),
                            subject=subject,
                            evidence=[
                                (
                                    f"goals.value.rows[{goal_index}].waiting_until_age_s",
                                    overdue,
                                ),
                                (
                                    f"goals.value.rows[{goal_index}].last_turn_age_s",
                                    last_turn_age,
                                ),
                                (
                                    f"goals.value.rows[{goal_index}].consecutive_parse_failures",
                                    row.get("consecutive_parse_failures"),
                                ),
                                (
                                    "goals.value.rows"
                                    f"[{goal_index}].consecutive_transport_failures",
                                    row.get("consecutive_transport_failures"),
                                ),
                                (
                                    join(
                                        "profiles.profiles.value.profiles",
                                        active["index"] if active else 0,
                                        "active_sessions",
                                        "age_s",
                                    ),
                                    active["age_s"] if active else None,
                                ),
                            ],
                            reason=reason,
                            now=now,
                        )
                    )

    loop_rows = _rows(loops)
    if _unreadable(loops):
        findings.append(
            _finding(
                detector="N2",
                rule="loop_stalled",
                severity="warning",
                state="insufficient_evidence",
                node=node,
                subject="loops",
                evidence=[("loops.state", loops.get("state"))],
                reason="loop state is unreachable/unknown: overdue deadlines are not judged",
                now=now,
            )
        )
    elif loop_rows is not None:
        for loop_index, row in enumerate(loop_rows):
            if str(row.get("status") or "") != "running":
                continue
            age = row.get("next_due_age_s")
            if not isinstance(age, int):
                state = "insufficient_evidence"
                reason = "next_due_at missing: overdue cannot be judged"
            elif age >= 3 * thresholds.loop_ticker_s:
                state, reason = (
                    "firing",
                    "loop is at least three ticker periods overdue (>= 3 x loop_ticker_s)",
                )
            else:
                state, reason = "ok", ""
            findings.append(
                _finding(
                    detector="N2",
                    rule="loop_stalled",
                    severity="warning",
                    state=state,
                    node=node,
                    profile=row.get("profile"),
                    subject=str(row.get("key") or "loop:?"),
                    evidence=[
                        (f"loops.value.rows[{loop_index}].next_due_age_s", age),
                    ],
                    reason=reason,
                    now=now,
                )
            )

            max_ticks = row.get("max_ticks")
            ticks_used = row.get("ticks_used")
            if isinstance(max_ticks, int) and isinstance(ticks_used, int) and max_ticks > 0:
                findings.append(
                    _finding(
                        detector="N2",
                        rule="loop_exhausted",
                        severity="warning",
                        state="firing" if ticks_used >= max_ticks else "ok",
                        node=node,
                        profile=row.get("profile"),
                        subject=str(row.get("key") or "loop:?"),
                        evidence=[
                            (f"loops.value.rows[{loop_index}].ticks_used", ticks_used),
                            (f"loops.value.rows[{loop_index}].max_ticks", max_ticks),
                        ],
                        reason=(
                            "loop has consumed its whole tick budget (max_ticks) and will stop "
                            "ticking (DESIGN §5.4 loop bounds)"
                            if ticks_used >= max_ticks
                            else ""
                        ),
                        now=now,
                    )
                )

    blocked_rows = _task_rows(boards or {}, task_rows)
    for slug, rows in blocked_rows.items():
        for index, row in enumerate(rows):
            if str(row.get("status") or "") != "blocked":
                continue
            if str(row.get("block_kind") or "") in AWAITING_BLOCK_KINDS:
                continue
            age = _age(row.get("created_at"), now)
            if age is None:
                continue
            findings.append(
                _finding(
                    detector="N2",
                    rule="stuck_in_blocked",
                    severity="warning",
                    state="firing" if age > thresholds.blocked_stale_s else "ok",
                    node=node,
                    board=slug,
                    subject=f"task:{row.get('id')}",
                    evidence=[
                        (
                            f"boards.{slug}.tasks.value.rows[{index}].created_at",
                            row.get("created_at"),
                        ),
                        (
                            f"boards.{slug}.tasks.value.rows[{index}].block_kind",
                            row.get("block_kind"),
                        ),
                    ],
                    reason=(
                        "task has been blocked beyond blocked_stale_s without waiting on a "
                        "human/peer block kind (DESIGN §5.7)"
                        if age > thresholds.blocked_stale_s
                        else ""
                    ),
                    now=now,
                )
            )

    cron_value = _value(cron)
    if _unreadable(cron):
        findings.append(
            _finding(
                detector="N2",
                rule="ticker_silent",
                severity="warning",
                state="insufficient_evidence",
                node=node,
                subject="cron",
                evidence=[("cron.state", cron.get("state"))],
                reason="cron state is unreachable/unknown: ticker silence is not judged",
                now=now,
            )
        )
    elif cron_value is not None:
        for cron_index, row in enumerate(
            cron_value.get("cron", []) if isinstance(cron_value.get("cron"), list) else []
        ):
            if not isinstance(row, dict) or row.get("exists") is False:
                continue
            profile = row.get("profile")
            ticker = row.get("ticker_heartbeat")
            if not isinstance(ticker, dict) or ticker.get("exists") is False:
                continue
            age = ticker.get("content_age_s")
            if not isinstance(age, int):
                state, reason = "insufficient_evidence", "ticker heartbeat age unreadable"
            elif age > thresholds.cron_heartbeat_s:
                state, reason = "firing", "cron ticker heartbeat silent beyond cron_heartbeat_s"
            else:
                state, reason = "ok", ""
            findings.append(
                _finding(
                    detector="N2",
                    rule="ticker_silent",
                    severity="warning",
                    state=state,
                    node=node,
                    profile=profile,
                    subject=f"profile:{profile or '<root>'}",
                    evidence=[
                        (
                            f"cron.value.cron[{cron_index}].ticker_heartbeat.content_age_s",
                            age,
                        ),
                        (
                            f"cron.value.cron[{cron_index}].ticker_heartbeat.exists",
                            ticker.get("exists"),
                        ),
                    ],
                    reason=reason,
                    now=now,
                )
            )

    _detect_cron_verdicts(findings, node=node, cron=cron, thresholds=thresholds, now=now)
    # m2d-03: link the two liveness verdicts here, at their only producer, so every
    # consumer (snapshot, findings CLI, MCP) sees the same references.
    return link_related_findings(_dedupe(findings))


def _tw_source_rows(source: Any) -> list[Any]:
    """Rows from a ``task_workspaces`` envelope, which may hold a list or a rows dict."""

    if isinstance(source, list):
        return source
    if isinstance(source, dict):
        value = source.get("value")
        if isinstance(value, list):
            return value
        if isinstance(value, dict):
            rows = value.get("rows")
            return rows if isinstance(rows, list) else []
    return []


def _detect_cron_verdicts(
    findings: list[Finding],
    *,
    node: str,
    cron: dict[str, Any],
    thresholds: ThresholdsCfg,
    now: int,
) -> None:
    """DESIGN §5.5 [RV-M2 M2-M2]: three independent per-profile cron verdicts."""

    cron_value = _value(cron)
    rows = (
        cron_value.get("cron", [])
        if cron_value is not None and isinstance(cron_value.get("cron"), list)
        else []
    )
    if _unreadable(cron) or cron_value is None:
        for rule in ("scheduler_alive", "scheduler_firing", "job_outcomes"):
            findings.append(
                _finding(
                    detector="N2",
                    rule=rule,
                    severity="warning",
                    state="insufficient_evidence",
                    node=node,
                    subject="cron",
                    evidence=[("cron.state", cron.get("state"))],
                    reason=f"cron state is unreachable/unknown: {rule} is not judged",
                    now=now,
                )
            )
        return

    heartbeat_window = max(1, thresholds.cron_heartbeat_s)
    for cron_index, row in enumerate(rows):
        if not isinstance(row, dict) or row.get("exists") is False:
            continue
        profile = row.get("profile")
        ticker = row.get("ticker_heartbeat")
        hb_age = ticker.get("content_age_s") if isinstance(ticker, dict) else None
        writer_pid = ticker.get("writer_pid") if isinstance(ticker, dict) else None
        writer_alive = ticker.get("writer_alive") if isinstance(ticker, dict) else None
        lock = (
            row.get("locks", {}).get(".jobs.lock") if isinstance(row.get("locks"), dict) else None
        )
        # ``.jobs.lock`` is a persistent flock anchor: upstream never refreshes its
        # mtime while healthy, so lock age is inert payload context only and MUST
        # NOT be a firing signal (DESIGN §5.5 [RV-M2 M2-M7]).

        # scheduler_alive: heartbeat age <= heartbeat window AND the writer pid is alive.
        if not isinstance(hb_age, int):
            alive_state = "insufficient_evidence"
            alive_reason = "ticker heartbeat age unreadable: scheduler liveness is not judged"
        elif isinstance(writer_alive, bool) and writer_alive is False:
            alive_state = "firing"
            alive_reason = "ticker heartbeat writer pid is dead: the scheduler is not running"
        elif writer_pid is None or writer_alive is None:
            alive_state = "insufficient_evidence"
            alive_reason = (
                "ticker heartbeat carries no writer pid (E_PLATFORM_UNSUPPORTED): "
                "writer liveness cannot be verified"
            )
        elif hb_age > heartbeat_window:
            alive_state = "firing"
            alive_reason = "ticker heartbeat is older than the cron heartbeat window"
        else:
            alive_state, alive_reason = "ok", ""
        findings.append(
            _finding(
                detector="N2",
                rule="scheduler_alive",
                severity="warning",
                state=alive_state,
                node=node,
                profile=profile,
                subject=f"profile:{profile or '<root>'}",
                evidence=[
                    (
                        f"cron.value.cron[{cron_index}].ticker_heartbeat.content_age_s",
                        hb_age,
                    ),
                    (
                        f"cron.value.cron[{cron_index}].ticker_heartbeat.writer_pid",
                        writer_pid,
                    ),
                    (
                        f"cron.value.cron[{cron_index}].ticker_heartbeat.writer_alive",
                        writer_alive,
                    ),
                    (join(f"cron.value.cron[{cron_index}].locks", ".jobs.lock"), lock),
                ],
                reason=alive_reason,
                now=now,
            )
        )

        # scheduler_firing: last success age <= window while at least one job is due.
        jobs_raw = row.get("jobs")
        jobs: dict[str, Any] = jobs_raw if isinstance(jobs_raw, dict) else {}
        detail_raw = jobs.get("detail")
        detail: list[Any] = detail_raw if isinstance(detail_raw, list) else []
        due = [
            (job_index, job)
            for job_index, job in enumerate(detail)
            if isinstance(job, dict)
            and job.get("enabled") is not False
            and isinstance(job.get("next_run_age_s"), int)
        ]
        last_success = row.get("ticker_last_success")
        success_age = last_success.get("content_age_s") if isinstance(last_success, dict) else None
        if not due:
            firing_state, firing_reason = "ok", ""
        elif not isinstance(success_age, int):
            firing_state = "insufficient_evidence"
            firing_reason = "no ticker_last_success marker while a job is due: firing is not judged"
        elif success_age > heartbeat_window:
            firing_state = "firing"
            firing_reason = (
                "jobs are due but the ticker has not recorded a success within the "
                "cron heartbeat window"
            )
        else:
            firing_state, firing_reason = "ok", ""
        findings.append(
            _finding(
                detector="N2",
                rule="scheduler_firing",
                severity="warning",
                state=firing_state,
                node=node,
                profile=profile,
                subject=f"profile:{profile or '<root>'}",
                evidence=[(f"cron.value.cron[{cron_index}].ticker_last_success", last_success)]
                + [
                    (f"cron.value.cron[{cron_index}].jobs.detail[{job_index}]", job)
                    for job_index, job in due[:5]
                ],
                reason=firing_reason,
                now=now,
            )
        )

        # job_outcomes: execution statuses, plus missed expected occurrences.  A run is
        # only labelled missed once the reclaim window has passed, so in-flight runs
        # (claimed/running) are never mislabelled.
        executions_raw = row.get("executions")
        executions: dict[str, Any] = executions_raw if isinstance(executions_raw, dict) else {}
        last_raw = executions.get("last_by_job")
        last_by_job: dict[str, Any] = last_raw if isinstance(last_raw, dict) else {}
        missed: list[tuple[int, dict[str, Any]]] = []
        for job_index, job in due:
            timeout = job.get("timeout_s")
            timeout_s = timeout if isinstance(timeout, int) and not isinstance(timeout, bool) else 0
            # DESIGN §5.5: the reclaim window covers the longest legitimate execution —
            # three job timeouts, the cron script timeout floor, and 2 h.
            reclaim = max(
                3 * max(timeout_s, 0),
                max(thresholds.cron_script_timeout_s, 0),
                RECLAIM_WINDOW_FLOOR_S,
            )
            overdue = job.get("next_run_age_s")
            if not isinstance(overdue, int) or overdue <= reclaim:
                continue
            last = last_by_job.get(str(job.get("id")))
            if isinstance(last, dict):
                if last.get("status") in {"claimed", "running"}:
                    continue
                age = last.get("age_s")
                if isinstance(age, int) and age <= reclaim:
                    continue
            missed.append((job_index, job))
        outcomes_state = "firing" if missed else "ok"
        findings.append(
            _finding(
                detector="N2",
                rule="job_outcomes",
                severity="warning",
                state=outcomes_state,
                node=node,
                profile=profile,
                subject=f"profile:{profile or '<root>'}",
                evidence=[
                    (f"cron.value.cron[{cron_index}].executions.counts", executions.get("counts")),
                    (f"cron.value.cron[{cron_index}].executions.total", executions.get("total")),
                ]
                + [
                    (f"cron.value.cron[{cron_index}].jobs.detail[{job_index}]", job)
                    for job_index, job in missed[:5]
                ],
                reason=(
                    "scheduled jobs are past their reclaim window with no recorded run "
                    "(missed executions)"
                    if missed
                    else ""
                ),
                now=now,
            )
        )


# --- N3: dispatch guard -------------------------------------------------------------


def detect_n3(
    *,
    node: str,
    boards: dict[str, dict[str, Any]],
    dispatch_guard: dict[str, Any],
    thresholds: ThresholdsCfg,
    now: int,
) -> list[Finding]:
    """Unintended workers, unauthorized claims and auto-decompose churn."""
    findings: list[Finding] = []
    worker_env = dispatch_guard.get("worker_processes")
    worker_value = _value(worker_env)
    workers = worker_value.get("workers", []) if worker_value else []

    for worker_index, worker in enumerate(workers if isinstance(workers, list) else []):
        if not isinstance(worker, dict) or worker.get("alive") is not True:
            continue
        slug = str(worker.get("board") or "")
        subject = f"pid:{worker.get('pid')}"
        tasks_env = _board_tasks(boards, slug)
        rows = _rows(tasks_env)
        value = _value(tasks_env)
        truncated = bool(value.get("truncated")) if value else False
        if rows is None or truncated:
            findings.append(
                _finding(
                    detector="N3",
                    rule="unintended_worker",
                    severity="error",
                    state="insufficient_evidence",
                    node=node,
                    board=slug or None,
                    subject=subject,
                    evidence=[
                        (
                            f"boards.{slug}.tasks.state",
                            tasks_env.get("state") if tasks_env else None,
                        ),
                        (f"boards.{slug}.tasks.value.truncated", truncated),
                    ],
                    reason=(
                        "board task set missing/unreachable/truncated: claimability is not judged"
                    ),
                    now=now,
                )
            )
            continue
        claimable = [
            row
            for row in rows
            if str(row.get("status") or "") in CLAIMABLE_STATUSES
            and not row.get("assignee")
            and not row.get("block_kind")
        ]
        findings.append(
            _finding(
                detector="N3",
                rule="unintended_worker",
                severity="error",
                state="firing" if not claimable else "ok",
                node=node,
                board=slug,
                subject=subject,
                evidence=[
                    (
                        f"dispatch_guard.worker_processes.value.workers[{worker_index}].alive",
                        True,
                    ),
                    (f"boards.{slug}.tasks.value.total", len(rows)),
                ],
                reason=(
                    "live-probed worker on a board with zero legitimately claimable tasks"
                    if not claimable
                    else ""
                ),
                now=now,
            )
        )

    if not worker_value:
        findings.append(
            _finding(
                detector="N3",
                rule="unintended_worker",
                severity="error",
                state="insufficient_evidence",
                node=node,
                subject="workers",
                evidence=[
                    (
                        "dispatch_guard.worker_processes.state",
                        worker_env.get("state") if worker_env else None,
                    )
                ],
                reason="board-claim probes unreadable: unintended starts are not judged",
                now=now,
            )
        )

    claims_env = dispatch_guard.get("claim_without_assign")
    claims_value = _value(claims_env)
    if claims_value is None:
        findings.append(
            _finding(
                detector="N3",
                rule="unauthorized_claim",
                severity="error",
                state="insufficient_evidence",
                node=node,
                subject="claims",
                evidence=[
                    (
                        "dispatch_guard.claim_without_assign.state",
                        claims_env.get("state") if claims_env else None,
                    )
                ],
                reason="claim/assignment history unreadable: unauthorized claims are not judged",
                now=now,
            )
        )
    else:
        evidence_rows = claims_value.get("evidence", [])
        for claim_index, row in enumerate(evidence_rows if isinstance(evidence_rows, list) else []):
            if not isinstance(row, dict):
                continue
            claim_board = row.get("board")
            findings.append(
                _finding(
                    detector="N3",
                    rule="unauthorized_claim",
                    severity="error",
                    state="firing",
                    node=node,
                    board=claim_board,
                    subject=f"task:{row.get('task_id')}",
                    evidence=[
                        (
                            f"dispatch_guard.claim_without_assign.value.evidence[{claim_index}]",
                            row,
                        ),
                    ],
                    reason="claimed task has no preceding assigned event for that task",
                    now=now,
                )
            )
        if not evidence_rows:
            findings.append(
                _finding(
                    detector="N3",
                    rule="unauthorized_claim",
                    severity="error",
                    state="ok",
                    node=node,
                    subject="claims",
                    evidence=[("dispatch_guard.claim_without_assign.value.count", 0)],
                    reason="",
                    now=now,
                )
            )

    churn_env = dispatch_guard.get("auto_decompose")
    churn_value = _value(churn_env)
    if churn_value is None:
        findings.append(
            _finding(
                detector="N3",
                rule="auto_decompose_churn",
                severity="warning",
                state="insufficient_evidence",
                node=node,
                subject="auto_decompose",
                evidence=[
                    (
                        "dispatch_guard.auto_decompose.state",
                        churn_env.get("state") if churn_env else None,
                    )
                ],
                reason="auto-decomposer task history unreadable: churn is not judged",
                now=now,
            )
        )
    else:
        raw_count = churn_value.get("count")
        count = raw_count if isinstance(raw_count, int) else 0
        exempted = churn_value.get("exempted")
        exempted = exempted if isinstance(exempted, int) else 0
        effective = churn_value.get("effective_count")
        if not isinstance(effective, int):
            effective = count - exempted
        findings.append(
            _finding(
                detector="N3",
                rule="auto_decompose_churn",
                severity="warning",
                state="firing" if effective > 0 else "ok",
                node=node,
                subject="auto_decompose",
                evidence=[
                    ("dispatch_guard.auto_decompose.value.count", count),
                    ("dispatch_guard.auto_decompose.value.exempted", exempted),
                    (
                        "dispatch_guard.auto_decompose.value.first_20",
                        churn_value.get("first_20", []),
                    ),
                ],
                reason="auto-decomposer created tasks; expected 0 without an owner marker"
                if count > 0
                else "",
                now=now,
            )
        )
    _detect_dispatch_config_drift(findings, node=node, dispatch_guard=dispatch_guard, now=now)
    _detect_dispatch_events(findings, node=node, boards=boards, thresholds=thresholds, now=now)
    return _dedupe(findings)


DRIFT_EXPECTED_DEFAULTS: Final[dict[str, bool]] = {
    "auto_decompose": False,
    "dispatch_in_gateway": False,
}
RECLAIM_STORM_WINDOW_S: Final = 600
#: DESIGN §5.5: floor of the missed-run reclaim window (2 h).
RECLAIM_WINDOW_FLOOR_S: Final = 7200
#: Upstream dispatch-guard vocabulary (hermes_cli/kanban_db_dispatch.py, verified
#: 2026-12-09): ``spawn_failed`` is a ``task_runs.outcome``, never a ``task_events``
#: kind. What the dispatcher actually appends is ``respawn_guarded`` (guard refused a
#: respawn during a failure/rate-limit cooldown) and ``gave_up`` (terminal after
#: ``failure_limit``). Treat all of them as spawn failures; ``spawn_failed`` stays
#: accepted as an alias so DESIGN's wording and older DBs keep working.
SPAWN_FAILURE_EVENT_KINDS: Final = frozenset({"spawn_failed", "respawn_guarded", "gave_up"})
#: A streak only means "the dispatcher is flailing now": the newest failure must sit
#: inside one reclaim window (the dispatcher ticks every 60 s).
SPAWN_FAILURE_WINDOW_S: Final = RECLAIM_STORM_WINDOW_S


def _detect_dispatch_config_drift(
    findings: list[Finding],
    *,
    node: str,
    dispatch_guard: dict[str, Any],
    now: int,
) -> None:
    """DESIGN §5.7 item 4: effective dispatch config must match the configured file."""

    env = dispatch_guard.get("config_drift")
    value = _value(env)
    if value is None:
        findings.append(
            _finding(
                detector="N3",
                rule="config_drift",
                severity="warning",
                state="insufficient_evidence",
                node=node,
                subject="config",
                evidence=[("dispatch_guard.config_drift.state", env.get("state") if env else None)],
                reason="dispatch config unreadable: drift is not judged",
                now=now,
            )
        )
        return

    file_raw = value.get("file_values")
    file_values: dict[str, Any] = file_raw if isinstance(file_raw, dict) else {}
    eff_raw = value.get("effective_values")
    effective_values: dict[str, Any] = eff_raw if isinstance(eff_raw, dict) else {}
    drifted: list[str] = []
    for key, expected in DRIFT_EXPECTED_DEFAULTS.items():
        # An unset key takes the upstream default; an explicit True deviates from the
        # expectation that gateways run with dispatch/DECOMpose disabled.
        observed = effective_values.get(key, file_values.get(key, expected))
        if observed is True and expected is False:
            drifted.append(key)
    for key in DRIFT_KEYS:
        if key in file_values and key in effective_values:
            if file_values[key] != effective_values[key]:
                drifted.append(key)
    drifted = sorted(set(drifted))
    # A key absent from both the file and the effective view is not the upstream
    # default - it is unknown, and unknown must never read as ok (DESIGN 3.2).
    unverifiable = sorted(
        key
        for key in DRIFT_EXPECTED_DEFAULTS
        if key not in effective_values and key not in file_values
    )
    if drifted:
        drift_state = "firing"
        drift_reason = (
            "effective dispatch config deviates from the configured kanban block: "
            + ", ".join(drifted)
        )
    elif value.get("effective_error") or unverifiable:
        drift_state = "insufficient_evidence"
        drift_reason = (
            "effective dispatch config cannot be verified (missing: "
            + ", ".join(unverifiable or ["effective_values"])
            + "): drift is not judged"
        )
    else:
        drift_state, drift_reason = "ok", ""
    findings.append(
        _finding(
            detector="N3",
            rule="config_drift",
            severity="warning",
            state=drift_state,
            node=node,
            subject="config",
            evidence=[
                ("dispatch_guard.config_drift.value.file_values", file_values),
                ("dispatch_guard.config_drift.value.effective_values", effective_values),
                ("dispatch_guard.config_drift.value.missing_keys", value.get("missing_keys")),
            ],
            reason=drift_reason,
            now=now,
        )
    )


def _detect_dispatch_events(
    findings: list[Finding],
    *,
    node: str,
    boards: dict[str, dict[str, Any]],
    thresholds: ThresholdsCfg,
    now: int,
) -> None:
    """DESIGN §5.7 item 5: reclaim storms and spawn-failure streaks per board."""

    limit = max(1, thresholds.failure_limit)
    storm_limit = max(1, thresholds.reclaim_storm_per_10min)
    for slug in sorted(boards):
        board = boards.get(slug)
        env = board.get("events") if isinstance(board, dict) else None
        env_value = _value(env) or {}
        rows_raw = env_value.get("rows") if isinstance(env_value, dict) else None
        rows = (
            [row for row in rows_raw if isinstance(row, dict)]
            if isinstance(rows_raw, list)
            else None
        )
        if _unreadable(env) or rows is None:
            findings.append(
                _finding(
                    detector="N3",
                    rule="reclaim_storm",
                    severity="warning",
                    state="insufficient_evidence",
                    node=node,
                    board=slug,
                    subject=f"board:{slug}",
                    evidence=[(f"boards.{slug}.events.state", env.get("state") if env else None)],
                    reason="event history unreadable: reclaim/spawn anomalies are not judged",
                    now=now,
                )
            )
            continue

        indexed = [
            (index, row)
            for index, row in enumerate(rows)
            if isinstance(row, dict) and isinstance(row.get("created_at"), int)
        ]
        stamped: list[tuple[int, int, dict[str, Any]]] = sorted(
            ((int(row["created_at"]), index, row) for index, row in indexed),
            key=lambda item: (item[0], item[1]),
        )
        recent: list[tuple[int, dict[str, Any]]] = [
            (index, row)
            for created_at, index, row in stamped
            if row.get("kind") in {"reclaimed", "stale"}
            and 0 <= now - created_at <= RECLAIM_STORM_WINDOW_S
        ]
        findings.append(
            _finding(
                detector="N3",
                rule="reclaim_storm",
                severity="warning",
                # DESIGN §5.7: fires on MORE THAN ``reclaim_storm_per_10min`` reclaims in
                # the window (default 5 ⇒ 5 is ok, 6 fires), not at-or-above.
                state="firing" if len(recent) > storm_limit else "ok",
                node=node,
                board=slug,
                subject=f"board:{slug}",
                evidence=[
                    (f"boards.{slug}.events.value.rows[{index}]", row) for index, row in recent[:5]
                ]
                or [(f"boards.{slug}.events.value.total", env_value.get("total"))],
                reason=(
                    f"{len(recent)} reclaimed/stale events in the last "
                    f"{RECLAIM_STORM_WINDOW_S}s (threshold: more than {storm_limit})"
                    if len(recent) > storm_limit
                    else ""
                ),
                now=now,
            )
        )

        streak: list[tuple[int, dict[str, Any]]] = []
        for created_at, index, row in reversed(stamped):
            if row.get("kind") not in SPAWN_FAILURE_EVENT_KINDS:
                break
            if now - created_at > SPAWN_FAILURE_WINDOW_S:
                break
            streak.append((index, row))
            if len(streak) >= limit:
                break
        firing_streak = len(streak) >= limit
        findings.append(
            _finding(
                detector="N3",
                rule="spawn_failed",
                severity="warning",
                state="firing" if firing_streak else "ok",
                node=node,
                board=slug,
                subject=f"board:{slug}",
                evidence=[
                    (f"boards.{slug}.events.value.rows[{index}]", row)
                    for index, row in reversed(streak)
                ]
                or [(f"boards.{slug}.events.value.total", env_value.get("total"))],
                reason=(
                    f"{len(streak)} consecutive spawn-failure events "
                    f"({', '.join(sorted({str(row.get('kind')) for _, row in streak}))}) "
                    f"in the last {SPAWN_FAILURE_WINDOW_S}s (failure_limit {limit}): "
                    "the dispatcher is flailing"
                    if firing_streak
                    else ""
                ),
                now=now,
            )
        )


# --- N4: worktree integrity ---------------------------------------------------------


def _kanban_retention_days(dispatch_guard: dict[str, Any]) -> int | None:
    """Home-level ``kanban.done_sub_retention_days`` from the collected config section.

    Upstream keeps retention in the per-home kanban config
    (``gateway/kanban_watchers_common.py:_gc_retention_days``: default 30, 0 disables,
    fails safe to 30), not on board rows. Effective config wins over file values.
    """
    env = dispatch_guard.get("config_drift") if isinstance(dispatch_guard, dict) else None
    value = _value(env)
    if not isinstance(value, dict):
        return None
    for source in ("effective_values", "file_values"):
        section = value.get(source)
        if isinstance(section, dict):
            days = section.get(RETENTION_KEY)
            if isinstance(days, int) and not isinstance(days, bool):
                return days
    return None


def detect_n4(
    *,
    node: str,
    worktrees: dict[str, Any],
    task_rows: dict[str, list[dict[str, Any]]],
    thresholds: ThresholdsCfg,
    now: int,
    previous: dict[str, Any] | None = None,
    config_retention_days: int | None = None,
) -> list[Finding]:
    """Lost/orphan/abnormal worktrees and stale git registry entries."""
    findings: list[Finding] = []
    value = _value(worktrees)
    if value is None:
        findings.append(
            _finding(
                detector="N4",
                rule="worktree_orphan",
                severity="warning",
                state="insufficient_evidence",
                node=node,
                subject="worktrees",
                evidence=[("worktrees.worktrees.state", worktrees.get("state"))],
                reason="workspace scan unreadable: worktree integrity is not judged",
                now=now,
            )
        )
        return findings

    boards_raw = value.get("boards")
    raw_boards: list[Any] = boards_raw if isinstance(boards_raw, list) else []
    for board_index, board_row in enumerate(raw_boards):
        if not isinstance(board_row, dict):
            continue
        slug = str(board_row.get("board") or "")
        rows = task_rows.get(slug, [])
        raw_workspaces = board_row.get("workspaces")
        workspaces: list[Any] = raw_workspaces if isinstance(raw_workspaces, list) else []
        tw_env = board_row.get("task_workspaces")
        tw_rows = _list_rows(tw_env)
        tw_readable = tw_rows is not None
        dir_exists = board_row.get("workspaces_dir_exists") is True

        if not dir_exists or not tw_readable:
            why = (
                "workspaces dir missing/unreadable"
                if not dir_exists
                else (
                    "task_workspaces unreadable "
                    f"({tw_env.get('state') if isinstance(tw_env, dict) else 'absent'})"
                )
            )
            findings.append(
                _finding(
                    detector="N4",
                    rule="worktree_lost",
                    severity="error",
                    state="insufficient_evidence",
                    node=node,
                    board=slug,
                    subject=f"board:{slug}",
                    evidence=[
                        (
                            "worktrees.worktrees.value.boards"
                            f"[{board_index}].workspaces_dir_exists",
                            dir_exists,
                        ),
                        (
                            "worktrees.worktrees.value.boards"
                            f"[{board_index}].task_workspaces.state",
                            tw_env.get("state") if isinstance(tw_env, dict) else None,
                        ),
                    ],
                    reason=f"{why}: lost/abnormal worktrees are not judged (DESIGN §3.2)",
                    now=now,
                )
            )
            if not workspaces:
                if not tw_readable and dir_exists:
                    continue
                # Registry/repos facts below stay judgeable even when task_workspaces is
                # unreadable: they depend only on the workspace scan and git output.

        referenced: set[str] = set()
        for row in tw_rows or []:
            if isinstance(row.get("workspace_path"), str):
                referenced.add(row["workspace_path"])
        for row in rows:
            if isinstance(row.get("workspace_path"), str):
                referenced.add(row["workspace_path"])

        # DESIGN §5.8: a dir whose owning task finished longer ago than the retention
        # window is an orphan too — `kanban gc` should already have reclaimed it.
        # Upstream keeps retention in the home `kanban:` config (default 30; 0 disables;
        # gateway/kanban_watchers_common.py:_gc_retention_days), never on board rows.
        # Operator override wins, then the collected home config, then the built-in default.
        retention_days = thresholds.orphan_retention_override_days
        if retention_days is None:
            retention_days = (
                config_retention_days
                if isinstance(config_retention_days, int)
                and not isinstance(config_retention_days, bool)
                else DONE_RETENTION_DAYS
            )
        retention_disabled = retention_days <= 0  # 0 (or negative) disables, upstream parity
        retention_s = max(retention_days, 0) * 86_400
        owner_rows: dict[str, list[tuple[int, dict[str, Any]]]] = {}
        for owner_index, owner in enumerate(rows):
            owner_path = owner.get("workspace_path")
            if isinstance(owner_path, str):
                owner_rows.setdefault(owner_path, []).append((owner_index, owner))

        for workspace_index, workspace in enumerate(workspaces):
            if not isinstance(workspace, dict):
                continue
            path = str(workspace.get("path") or "")
            owner_ages: list[int] = []
            retained_by_live_task = False
            for _owner_index, owner in owner_rows.get(path, []):
                if str(owner.get("status") or "") not in TERMINAL_TASK_STATUSES:
                    retained_by_live_task = True
                    break
                stamp = owner.get("completed_at")
                if stamp is None:
                    stamp = owner.get("created_at")
                age = _age(stamp, now)
                if age is not None:
                    owner_ages.append(age)
            expired_retention = (
                not retention_disabled
                and not retained_by_live_task
                and bool(owner_ages)
                and min(owner_ages) > retention_s
            )
            if path in referenced and not expired_retention:
                findings.append(
                    _finding(
                        detector="N4",
                        rule="worktree_orphan",
                        severity="warning",
                        state="ok",
                        node=node,
                        board=slug,
                        subject=f"worktree:{path}",
                        evidence=[
                            (
                                "worktrees.worktrees.value.boards"
                                f"[{board_index}].workspaces[{workspace_index}]",
                                workspace,
                            )
                        ],
                        reason="",
                        now=now,
                    )
                )
            else:
                findings.append(
                    _finding(
                        detector="N4",
                        rule="worktree_orphan",
                        severity="warning",
                        state="firing",
                        node=node,
                        board=slug,
                        subject=f"worktree:{path}",
                        evidence=[
                            (
                                "worktrees.worktrees.value.boards"
                                f"[{board_index}].workspaces[{workspace_index}].path",
                                path,
                            ),
                            (
                                "worktrees.worktrees.value.boards"
                                f"[{board_index}].workspaces[{workspace_index}].exists",
                                workspace.get("exists"),
                            ),
                        ],
                        reason=(
                            "workspace dir kept by a task that finished more than "
                            f"{retention_days}d ago (done_sub_retention_days: kanban gc "
                            "should have reclaimed it)"
                            if expired_retention
                            else (
                                "workspace dir exists but no task or task_workspaces "
                                "row references it"
                            )
                        ),
                        now=now,
                    )
                )

        existing_paths = {
            str(workspace.get("path")) for workspace in workspaces if isinstance(workspace, dict)
        }
        by_id = {str(row.get("id")): row for row in rows}
        row_index_by_id = {str(row.get("id")): index for index, row in enumerate(rows)}
        for tw_index, tw_row in enumerate(tw_rows or []):
            task_id = str(tw_row.get("task_id") or "")
            tw_path = tw_row.get("workspace_path")
            task = by_id.get(task_id, {})
            status = str(task.get("status") or "")
            if status not in LIVE_TASK_STATUSES:
                if tw_rows is not None:
                    findings.append(
                        _finding(
                            detector="N4",
                            rule="worktree_lost",
                            severity="error",
                            state="ok",
                            node=node,
                            board=slug,
                            subject=f"task:{task_id}",
                            evidence=[
                                (
                                    f"boards.{slug}.tasks.value"
                                    f".rows[{row_index_by_id.get(task_id, 0)}].status",
                                    status,
                                )
                            ],
                            reason="",
                            now=now,
                        )
                    )
                continue
            missing = tw_path not in existing_paths
            findings.append(
                _finding(
                    detector="N4",
                    rule="worktree_lost",
                    severity="error",
                    state="firing" if missing else "ok",
                    node=node,
                    board=slug,
                    subject=f"task:{task_id}",
                    evidence=[
                        (
                            "worktrees.worktrees.value.boards"
                            f"[{board_index}].task_workspaces.value.rows"
                            f"[{tw_index}].workspace_path",
                            tw_path,
                        ),
                        (
                            f"boards.{slug}.tasks.value"
                            f".rows[{row_index_by_id.get(task_id, 0)}].status",
                            status,
                        ),
                    ],
                    reason=(
                        "live task's persisted workspace path no longer exists" if missing else ""
                    ),
                    now=now,
                )
            )

        # DESIGN §5.8 [RV-M2 M2-M4]: abnormal cleanup needs the last-good store.  The
        # store is process-lifetime and in-memory (core/lastgood.py); no history means
        # insufficient_evidence, never a vacuous ok.
        previous_value = _value(previous.get("worktrees")) if isinstance(previous, dict) else None
        prev_boards = previous_value.get("boards") if isinstance(previous_value, dict) else None
        previous_board = None
        if isinstance(prev_boards, list):
            previous_board = next(
                (row for row in prev_boards if isinstance(row, dict) and row.get("board") == slug),
                None,
            )
        dir_exists_raw = board_row.get("workspaces_dir_exists")
        if dir_exists_raw is not False and (previous_value is None or previous_board is None):
            findings.append(
                _finding(
                    detector="N4",
                    rule="worktree_abnormal_cleanup",
                    severity="error",
                    state="insufficient_evidence",
                    node=node,
                    board=slug,
                    subject=f"cleanup:{slug}",
                    evidence=[
                        (
                            f"worktrees.worktrees.value.boards[{board_index}].workspaces",
                            workspaces,
                        )
                    ],
                    reason=(
                        "no last-good snapshot store: unexpected deletion cannot be told apart "
                        "from a healthy gc (DESIGN §5.8)"
                    ),
                    now=now,
                )
            )
        elif dir_exists_raw is not False and isinstance(previous_board, dict):
            prev_rows = previous_board.get("workspaces")
            prev_present = {
                str(row.get("path"))
                for row in (prev_rows if isinstance(prev_rows, list) else [])
                if isinstance(row, dict) and row.get("exists") is not False and row.get("path")
            }
            present_now = {
                str(workspace.get("path"))
                for workspace in workspaces
                if workspace.get("exists") is not False and workspace.get("path")
            }
            vanished = sorted(prev_present - present_now)
            owners: dict[str, str] = {}
            for source in (tw_rows or [], previous_board.get("task_workspaces")):
                rows_iter = _tw_source_rows(source)
                for row in rows_iter:
                    if isinstance(row, dict) and row.get("workspace_path"):
                        owners[str(row["workspace_path"])] = str(row.get("task_id") or "")
            unexpected: list[tuple[str, str]] = []
            unknown: list[str] = []
            for path in vanished:
                task_id = owners.get(path) or Path(path).name
                status = str(by_id.get(task_id, {}).get("status") or "")
                if not status:
                    unknown.append(path)
                elif status not in TERMINAL_TASK_STATUSES:
                    unexpected.append((path, task_id))
                # Terminal owner: a healthy kanban gc reclaimed the dir inside the
                # retention window; nothing to report.
            for path, task_id in unexpected:
                findings.append(
                    _finding(
                        detector="N4",
                        rule="worktree_abnormal_cleanup",
                        severity="error",
                        state="firing",
                        node=node,
                        board=slug,
                        subject=f"cleanup:{path}",
                        evidence=[
                            (
                                f"boards.{slug}.tasks.value.rows"
                                f"[{row_index_by_id.get(task_id, 0)}].status",
                                str(by_id.get(task_id, {}).get("status") or ""),
                            ),
                            (
                                f"worktrees.worktrees.value.boards[{board_index}]"
                                ".workspaces_dir_exists",
                                dir_exists_raw,
                            ),
                        ],
                        reason=(
                            "workspace dir was present in the last-good snapshot and is gone "
                            "now while its owning task is not terminal"
                        ),
                        now=now,
                    )
                )
            for path in unknown:
                findings.append(
                    _finding(
                        detector="N4",
                        rule="worktree_abnormal_cleanup",
                        severity="error",
                        state="insufficient_evidence",
                        node=node,
                        board=slug,
                        subject=f"cleanup:{path}",
                        evidence=[
                            (
                                f"worktrees.worktrees.value.boards[{board_index}]"
                                ".workspaces_dir_exists",
                                dir_exists_raw,
                            ),
                            (f"boards.{slug}.tasks.value.total", len(rows)),
                        ],
                        reason=(
                            "workspace dir vanished but its owning task is not in the current "
                            "task rows: terminality cannot be judged"
                        ),
                        now=now,
                    )
                )
            if not unexpected and not unknown:
                findings.append(
                    _finding(
                        detector="N4",
                        rule="worktree_abnormal_cleanup",
                        severity="error",
                        state="ok",
                        node=node,
                        board=slug,
                        subject=f"cleanup:{slug}",
                        evidence=[
                            (
                                f"worktrees.worktrees.value.boards[{board_index}]"
                                ".workspaces_dir_exists",
                                dir_exists_raw,
                            ),
                            (f"boards.{slug}.tasks.value.total", len(rows)),
                        ],
                        reason="",
                        now=now,
                    )
                )

        repos_raw = board_row.get("repos")
        raw_repos: list[Any] = repos_raw if isinstance(repos_raw, list) else []
        for repo_index, repo in enumerate(raw_repos):
            if not isinstance(repo, dict):
                continue
            registry_raw = repo.get("registry")
            raw_registry: list[Any] = registry_raw if isinstance(registry_raw, list) else []
            for entry_index, entry in enumerate(raw_registry):
                if not isinstance(entry, dict) or entry.get("checkout_exists") is not False:
                    continue
                findings.append(
                    _finding(
                        detector="N4",
                        rule="worktree_registry_stale",
                        severity="warning",
                        state="firing",
                        node=node,
                        board=slug,
                        subject=f"registry:{entry.get('name')}",
                        evidence=[
                            (
                                "worktrees.worktrees.value.boards"
                                f"[{board_index}].repos[{repo_index}]"
                                f".registry[{entry_index}]",
                                entry,
                            ),
                        ],
                        reason=".git/worktrees registry entry points at a missing checkout",
                        now=now,
                    )
                )
    return _dedupe(findings)


# --- assembly -----------------------------------------------------------------------


def evaluate_findings(
    *,
    node: str,
    boards: dict[str, dict[str, Any]],
    goals: dict[str, Any],
    loops: dict[str, Any],
    cron: dict[str, Any],
    dispatch_guard: dict[str, Any],
    worktrees: dict[str, Any],
    thresholds: ThresholdsCfg,
    now: int,
    previous_worktrees: dict[str, Any] | None = None,
    profiles: dict[str, Any] | None = None,
    poll_interval_s: int = 60,
) -> list[dict[str, Any]]:
    """Run every detector and return deduped finding envelopes (as plain dicts)."""
    task_rows: dict[str, list[dict[str, Any]]] = {}
    for slug in boards:
        task_rows[slug] = _rows(_board_tasks(boards, slug)) or []
    findings = [
        *detect_n1(
            node=node,
            boards=boards,
            dispatch_guard=dispatch_guard,
            goals=goals,
            thresholds=thresholds,
            now=now,
            task_rows=task_rows,
            profiles=profiles,
        ),
        *detect_n2(
            node=node,
            goals=goals,
            loops=loops,
            cron=cron,
            thresholds=thresholds,
            now=now,
            boards=boards,
            task_rows=task_rows,
            profiles=profiles,
            poll_interval_s=poll_interval_s,
        ),
        *detect_n3(
            node=node, boards=boards, dispatch_guard=dispatch_guard, thresholds=thresholds, now=now
        ),
        *detect_n4(
            node=node,
            worktrees=worktrees,
            task_rows=task_rows,
            thresholds=thresholds,
            now=now,
            previous=previous_worktrees,
            config_retention_days=_kanban_retention_days(dispatch_guard),
        ),
    ]
    merged = link_related_findings(_dedupe(findings))
    # M3.1c: lifecycle status + evidence-derived observation window. Applied last, so the
    # annotations describe the final set after dedupe/linking — no verdict is dropped here.
    annotated = annotate_lifecycle(
        merged,
        now=now,
        boards=boards,
        goals=goals,
        loops=loops,
        cron=cron,
        dispatch_guard=dispatch_guard,
        worktrees=worktrees,
        profiles=profiles,
    )
    return [finding.to_dict() for finding in annotated]


# --- cross-rule metadata (m2d-03) ---------------------------------------------------

#: The two per-profile liveness verdicts that overlap on one dead scheduler.
_LIVENESS_RULES: Final = ("ticker_silent", "scheduler_alive")


def link_related_findings(items: list[Finding]) -> list[Finding]:
    """Point overlapping per-profile liveness verdicts at each other (m2d-03).

    ``ticker_silent`` judges the cron heartbeat age, ``scheduler_alive`` judges the
    heartbeat writer pid as well as the age. A dead scheduler fails both, which used
    to look like two independent incidents per profile. Both rules stay — their
    evidence differs, and one can fire without the other (a stopped writer pid still
    carries a fresh heartbeat) — but each verdict now names its counterpart in
    ``related_finding`` so a consumer can collapse or suppress them.
    """
    pairs: dict[tuple[str, str | None], dict[str, Finding]] = {}
    for item in items:
        if item.rule in _LIVENESS_RULES:
            pairs.setdefault((item.node, item.profile), {})[item.rule] = item

    linked: dict[str, Finding] = {}
    for pair in pairs.values():
        ticker = pair.get("ticker_silent")
        alive = pair.get("scheduler_alive")
        if ticker is None or alive is None or ticker.finding_id == alive.finding_id:
            continue
        if ticker.state == "ok" and alive.state == "ok":
            # Both healthy is not an overlap worth flagging; the reference describes a
            # duplicated *incident*, so it appears only once one side is not ok.
            continue
        linked[ticker.finding_id] = replace(ticker, related_finding=(alive.finding_id,))
        linked[alive.finding_id] = replace(alive, related_finding=(ticker.finding_id,))
    if not linked:
        return items
    return [linked.get(item.finding_id, item) for item in items]


def suppress_duplicate_liveness(
    findings: Sequence[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Split findings into ``(kept, suppressed)`` for ``--no-suppressed`` (m2d-03).

    Only the narrow ``ticker_silent`` firing row is dropped, and only when its
    ``related_finding`` names a ``scheduler_alive`` row that is itself firing: that
    verdict already covers the same cron row with strictly more evidence (writer pid
    plus heartbeat age). Everything else — ok rows, ``insufficient_evidence`` rows,
    and every other rule — passes through untouched, so the unfiltered behaviour is
    exactly what the caller handed in.

    Returns the suppressed rows as well, so a renderer can keep the suppression
    auditable instead of silently shrinking the document.
    """
    firing_alive = {
        str(item.get("finding_id"))
        for item in findings
        if item.get("rule") == "scheduler_alive" and item.get("state") == "firing"
    }
    kept: list[dict[str, Any]] = []
    suppressed: list[dict[str, Any]] = []
    for item in findings:
        related = item.get("related_finding") or []
        duplicate = (
            item.get("rule") == "ticker_silent"
            and item.get("state") == "firing"
            and bool(firing_alive)
            and any(str(ref) in firing_alive for ref in related)
        )
        (suppressed if duplicate else kept).append(item)
    return kept, suppressed
