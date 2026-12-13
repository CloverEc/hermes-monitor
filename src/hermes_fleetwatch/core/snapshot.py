"""NodeSnapshot assembly: one read-only pass over a host's Hermes tree (DESIGN §3.1, §4).

M1b reads **every** configured home locally and emits the full M1 signal set per home:
node identity, boards (§4), gateway (§5.1), profiles (§5.2), goals/loops (§5.4), cron
(§5.5), dispatch-guard (§5.7), worktrees (§5.8) and log anomalies (§5.1). Remote homes
arrive with the SSH shim in M4.

``collect_local`` returns a :class:`NodeSnapshot` for a single-home config and a
:class:`LocalFleetSnapshot` when ``cfg.homes`` has more than one entry. Every emitted
signal is a DESIGN §3.2 envelope; :func:`exit_status` turns "any ``unreachable`` signal"
into the CLI's partial exit code (3).
"""

from __future__ import annotations

import json
import tempfile
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

from . import SCHEMA_VERSION
from .config import Config
from .dispatch_guard import collect_dispatch_guard
from .gateway import collect_gateway
from .kanban import enumerate_boards, read_board, read_current_slug
from .lastgood import LAST_GOOD, LastGoodStore
from .logs import collect_logs
from .nodes import mark_collisions, node_id
from .profile_scope import ProfileGate
from .profiles import collect_profiles
from .resources import collect_resources
from .rules import evaluate_findings, suppress_duplicate_liveness
from .sqlite_ro import TEMP_DIR_PREFIX, sweep_stale_temp_dirs
from .state import collect_state
from .worktrees import collect_worktrees

__all__ = [
    "EXIT_OK",
    "EXIT_PARTIAL",
    "FLEET_SECTIONS",
    "LocalFleetSnapshot",
    "NodeSnapshot",
    "collect_local",
    "envelope_states",
    "exit_status",
    "has_unreachable",
    "iter_envelopes",
]

EXIT_OK: Final = 0
EXIT_PARTIAL: Final = 3

#: Board signal names, in stable output order.
BOARD_SIGNALS: Final[tuple[str, ...]] = (
    "tasks",
    "runs",
    "events",
    "comments",
    "freshness",
)

#: Whole-home collector groups added in M1b.
FLEET_SECTIONS: Final[tuple[str, ...]] = (
    "gateway",
    "profiles",
    "goals",
    "loops",
    "cron",
    "dispatch_guard",
    "worktrees",
    "logs",
    "resources",
)


@dataclass
class NodeSnapshot:
    """One home's snapshot: identity, boards and every M1 collector section."""

    node: dict[str, Any]
    boards: dict[str, dict[str, Any]]
    gateway: dict[str, Any]
    profiles: dict[str, Any]
    config_echo: dict[str, Any]
    home: str
    read_at: int
    goals: dict[str, Any] = field(default_factory=dict)
    loops: dict[str, Any] = field(default_factory=dict)
    cron: dict[str, Any] = field(default_factory=dict)
    dispatch_guard: dict[str, Any] = field(default_factory=dict)
    worktrees: dict[str, Any] = field(default_factory=dict)
    logs: dict[str, Any] = field(default_factory=dict)
    #: §5.6 resource envelopes (M2b): resources.cpu / memory / disk / usage.
    resources: dict[str, Any] = field(default_factory=dict)
    #: M2a rule verdicts (DESIGN §5.4/§5.7/§5.8). Not §3.2 envelopes: each entry is a
    #: Finding record with its own state enum (firing/ok/insufficient_evidence).
    findings: list[dict[str, Any]] = field(default_factory=list)
    schema_version: int = SCHEMA_VERSION

    def to_dict(self, *, all_findings: bool = False, no_suppressed: bool = False) -> dict[str, Any]:
        """Serialise; by default ``findings`` carries firing + insufficient only.

        ``ok`` verdicts are audit noise in a live document (and dominated the wire
        size), so they are omitted unless ``all_findings`` is set (``--all``).
        ``findings_ok_count`` keeps the suppressed count visible instead of silent.

        ``no_suppressed`` (m2d-03, opt-in via ``--no-suppressed``) drops the narrow
        ``ticker_silent`` row when the paired ``scheduler_alive`` row already fires for
        the same profile. The rows are listed in ``findings_suppressed`` so the filter
        stays auditable, and the default (``False``) leaves the document untouched.
        """
        ok_count = sum(1 for item in self.findings if item.get("state") == "ok")
        findings = (
            self.findings if all_findings else [f for f in self.findings if f.get("state") != "ok"]
        )
        dropped: list[dict[str, Any]] = []
        if no_suppressed:
            findings, dropped = suppress_duplicate_liveness(findings)
        doc: dict[str, Any] = {
            "schema_version": self.schema_version,
            "node": self.node,
            "home": self.home,
            "read_at": self.read_at,
            "boards": self.boards,
            "gateway": self.gateway,
            "profiles": self.profiles,
            "goals": self.goals,
            "loops": self.loops,
            "cron": self.cron,
            "dispatch_guard": self.dispatch_guard,
            "worktrees": self.worktrees,
            "logs": self.logs,
            "resources": self.resources,
            "findings": findings,
            "findings_ok_count": ok_count,
            "config_echo": self.config_echo,
        }
        if no_suppressed:
            # Only present when the filter ran, so the default document keeps its shape.
            doc["findings_suppressed"] = [
                {"finding_id": item.get("finding_id"), "rule": item.get("rule")} for item in dropped
            ]
        return doc

    def to_json(
        self,
        *,
        indent: int | None = None,
        all_findings: bool = False,
        no_suppressed: bool = False,
    ) -> str:
        return json.dumps(
            self.to_dict(all_findings=all_findings, no_suppressed=no_suppressed),
            sort_keys=True,
            indent=indent,
        )


@dataclass
class LocalFleetSnapshot:
    """Every local home in one document (multi-home configs; remote nodes are M4)."""

    nodes: list[NodeSnapshot]
    config_echo: dict[str, Any]
    read_at: int
    schema_version: int = SCHEMA_VERSION

    def to_dict(self, *, all_findings: bool = False, no_suppressed: bool = False) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "read_at": self.read_at,
            "homes": [
                node.to_dict(all_findings=all_findings, no_suppressed=no_suppressed)
                for node in self.nodes
            ],
            "config_echo": self.config_echo,
        }

    def to_json(
        self,
        *,
        indent: int | None = None,
        all_findings: bool = False,
        no_suppressed: bool = False,
    ) -> str:
        return json.dumps(
            self.to_dict(all_findings=all_findings, no_suppressed=no_suppressed),
            sort_keys=True,
            indent=indent,
        )


Snapshot = NodeSnapshot | LocalFleetSnapshot


def collect_local(
    cfg: Config,
    *,
    tmp_root: str | Path | None = None,
    now: int | None = None,
    home: str | Path | None = None,
    last_good: LastGoodStore | None = None,
) -> Snapshot:
    """Read every configured home (or just ``home``) and assemble the snapshot.

    ``tmp_root`` is the caller-owned scratch directory for SQLite copies; when omitted
    a private, auto-removed temp dir is used. Nothing is written outside it.
    """
    read_at = int(time.time()) if now is None else int(now)
    homes = [Path(home).expanduser()] if home is not None else list(cfg.homes)
    scratch_owner: tempfile.TemporaryDirectory[str] | None = None
    root = Path(tmp_root).expanduser() if tmp_root is not None else None
    if root is None:
        scratch_owner = tempfile.TemporaryDirectory(prefix="fleetwatch-snapshot-")
        root = Path(scratch_owner.name)
    else:
        try:
            root.mkdir(parents=True, exist_ok=True)
        except OSError:
            scratch_owner = tempfile.TemporaryDirectory(prefix="fleetwatch-snapshot-")
            root = Path(scratch_owner.name)
        else:
            sweep_stale_temp_dirs(root)

    try:
        with tempfile.TemporaryDirectory(
            prefix=f"{TEMP_DIR_PREFIX}snapshot-", dir=str(root)
        ) as scratch:
            store = LAST_GOOD if last_good is None else last_good
            nodes = [
                _collect_home(cfg, home_path, Path(scratch), read_at, store) for home_path in homes
            ]
    finally:
        if scratch_owner is not None:
            scratch_owner.cleanup()

    # FM-39 §3: a copied install id seen with differing host attributes on distinct
    # homes is ambiguous; flag every member so no consumer can join across it silently.
    node_values: list[dict[str, Any]] = []
    for collected in nodes:
        if isinstance(collected.node, dict):
            value = collected.node.get("value")
            if isinstance(value, dict):
                node_values.append(value)
    mark_collisions(node_values)

    if len(nodes) == 1:
        return nodes[0]
    return LocalFleetSnapshot(nodes=nodes, config_echo=_safe_config(cfg, homes), read_at=read_at)


def iter_envelopes(snapshot: Snapshot) -> Iterator[dict[str, Any]]:
    """Yield every envelope in a snapshot, including nested collector envelopes."""
    if isinstance(snapshot, LocalFleetSnapshot):
        for node in snapshot.nodes:
            yield from iter_envelopes(node)
        return
    yield snapshot.node
    yield from _walk_envelopes(
        [
            snapshot.gateway,
            snapshot.profiles,
            snapshot.goals,
            snapshot.loops,
            snapshot.cron,
            snapshot.dispatch_guard,
            snapshot.worktrees,
            snapshot.logs,
            snapshot.resources,
        ]
    )
    for board in snapshot.boards.values():
        for signal in BOARD_SIGNALS:
            yield board[signal]


def envelope_states(snapshot: Snapshot) -> set[str]:
    """Distinct envelope states present in ``snapshot`` (for contract assertions)."""
    return {item["state"] for item in iter_envelopes(snapshot)}


def has_unreachable(snapshot: Snapshot) -> bool:
    """True when at least one signal is ``unreachable`` (CLI partial success)."""
    return any(item["state"] == "unreachable" for item in iter_envelopes(snapshot))


def exit_status(snapshot: Snapshot) -> int:
    """CLI status: 0 when every signal was read, 3 when any is unreachable."""
    return EXIT_PARTIAL if has_unreachable(snapshot) else EXIT_OK


def _walk_envelopes(value: Any) -> Iterator[dict[str, Any]]:
    """Yield envelope-shaped dicts from arbitrarily nested collector output."""
    if isinstance(value, dict):
        if _is_envelope(value):
            yield value
            return
        for item in value.values():
            yield from _walk_envelopes(item)
    elif isinstance(value, list):
        for item in value:
            yield from _walk_envelopes(item)


def _is_envelope(value: dict[str, Any]) -> bool:
    return {"signal", "state", "schema_version"} <= set(value)


def _live_gateway_version(gateway: dict[str, Any]) -> str | None:
    """``code_sha``/``code_version`` from a *fresh* gateway_state.json, else ``None``.

    The version component of ``node.identity`` is only trustworthy while the state record
    it came from is fresh; a stale record describes a build that may no longer be running
    (RV-M1 R-B6-2).
    """
    state = gateway.get("gateway.state")
    if not isinstance(state, dict) or state.get("state") != "ok":
        return None
    value = state.get("value")
    if not isinstance(value, dict) or not value.get("fresh"):
        return None
    for key in ("code_sha", "code_version"):
        candidate = value.get(key)
        if isinstance(candidate, str) and candidate:
            return candidate
    return None


def _collect_home(
    cfg: Config,
    home: Path,
    scratch: Path,
    read_at: int,
    last_good: LastGoodStore,
) -> NodeSnapshot:
    boards: dict[str, dict[str, Any]] = {}
    #: QA-001: board rows name profiles in ``assignee``/``actor``/``author``/... columns.
    #: A value naming a hidden profile is emitted as ``null`` (the unassigned shape) so
    #: the column cannot be used as an existence oracle.
    board_gate = ProfileGate.from_config(cfg)
    hidden_names = board_gate.denied_in(home)
    if home.is_dir():
        for location in enumerate_boards(home, scope=cfg.boards):
            data = read_board(
                location,
                tmp_root=scratch,
                copy_small_max_bytes=cfg.poll.copy_small_max_bytes,
                now=read_at,
            )
            boards[location.slug] = {
                "tasks": board_gate.collapse_board_fields(data.tasks, hidden_names),
                "runs": board_gate.collapse_board_fields(data.runs, hidden_names),
                "events": board_gate.collapse_board_fields(data.events, hidden_names),
                "comments": board_gate.collapse_board_fields(data.comments, hidden_names),
                "freshness": data.freshness,
            }

    state_sections = collect_state(
        home,
        cfg,
        now=read_at,
        tmp_root=scratch,
        copy_small_max_bytes=cfg.poll.copy_small_max_bytes,
    )
    gateway = collect_gateway(
        home,
        cfg,
        now=read_at,
        tmp_root=scratch,
        copy_small_max_bytes=cfg.poll.copy_small_max_bytes,
    )
    dispatch_guard = collect_dispatch_guard(
        home,
        cfg,
        now=read_at,
        tmp_root=scratch,
        copy_small_max_bytes=cfg.poll.copy_small_max_bytes,
    )
    worktrees = collect_worktrees(
        home,
        cfg,
        now=read_at,
        tmp_root=scratch,
        copy_small_max_bytes=cfg.poll.copy_small_max_bytes,
    )
    node = node_id(home, version=_live_gateway_version(gateway))
    node_value = node.get("value")
    node_name = (
        str(node_value.get("node_id") or home) if isinstance(node_value, dict) else str(home)
    )
    worktrees_status = worktrees.get("worktrees")
    previous_worktrees = last_good.get(str(home))
    profiles_section = collect_profiles(
        home,
        cfg,
        now=read_at,
        tmp_root=scratch,
        copy_small_max_bytes=cfg.poll.copy_small_max_bytes,
    )
    # m2c-01: the published document keeps the ``{"profiles": envelope}`` section shape,
    # but the rules judge an *envelope*. Unwrap exactly once, here in the adapter, the
    # same way ``worktrees`` is unwrapped above; anything else hands rules a wrapper with
    # no ``state`` and silently degrades every profile-dependent rule to insufficient.
    profiles = profiles_section["profiles"]
    findings = evaluate_findings(
        node=node_name,
        boards=boards,
        goals=state_sections["goals"],
        loops=state_sections["loops"],
        cron=state_sections["cron"],
        dispatch_guard=dispatch_guard,
        worktrees=worktrees_status if isinstance(worktrees_status, dict) else worktrees,
        thresholds=cfg.thresholds,
        now=read_at,
        profiles=profiles,
        poll_interval_s=cfg.poll.interval_s,
        previous_worktrees=previous_worktrees,
    )
    # Capture after judging: this poll becomes the last-good baseline for the next one.
    last_good.remember(
        str(home),
        worktrees_status if isinstance(worktrees_status, dict) else worktrees,
    )
    return NodeSnapshot(
        node=node,
        boards=boards,
        gateway=gateway,
        profiles=profiles_section,
        goals=state_sections["goals"],
        loops=state_sections["loops"],
        cron=state_sections["cron"],
        dispatch_guard=dispatch_guard,
        worktrees=worktrees,
        logs=collect_logs(home, cfg, now=read_at),
        resources=collect_resources(home, cfg, gateway=gateway, now=read_at),
        findings=findings,
        config_echo=_safe_config(cfg, [home]),
        home=str(home),
        read_at=read_at,
    )


def _safe_config(cfg: Config, homes: list[Path] | None = None) -> dict[str, Any]:
    """Config echo with no credentials: no ssh_key, no redaction patterns."""
    effective_homes = cfg.homes if homes is None else homes
    current = read_current_slug(effective_homes[0]) if effective_homes else None
    # An out-of-scope board must not even be named: the current pointer is echoed only
    # when the scope would have read it (RV-M1 R-B4-1).
    if current is not None and not cfg.boards.matches(current):
        current = None
    return {
        "homes": [str(home) for home in effective_homes],
        "nodes": [{"name": node.name, "enabled": node.enabled} for node in cfg.nodes],
        # Effective scope, not the raw config: what this snapshot could have seen.
        "boards": cfg.boards.to_dict(),
        "poll": cfg.poll.to_dict(),
        "thresholds": cfg.thresholds.to_dict(),
        "resources": cfg.resources.to_dict(),
        "http": cfg.http.to_dict(),
        "redaction": {
            "extra_patterns_count": len(cfg.redaction.extra_patterns),
            "extra_patterns_file": cfg.redaction.extra_patterns_file,
        },
        "boards_dir": str(effective_homes[0] / "kanban" / "boards") if effective_homes else None,
        "current_board": current,
        # Effective profile scope (FM-34a / QA-001): the one list every tool is gated
        # by. Echoed so a client can audit *why* a profile is absent without the
        # response ever naming a profile this echo does not contain.
        "sessions": {"allow_profiles": sorted(str(name) for name in cfg.sessions.allow_profiles)},
    }
