"""NodeSnapshot assembly: one read-only pass over a host's Hermes tree (DESIGN §3.1, §4).

M1a is local and single-home: ``collect_local(cfg)`` reads ``cfg.homes[0]`` and emits
the node identity plus one envelope set per board (tasks, runs, events, comments,
freshness). Gateway/profile collectors are placeholders here and land in M1b; the
multi-home loop and the SSH shim land in M1b/M4.

Every emitted signal is a DESIGN §3.2 envelope. :func:`exit_status` turns "any
``unreachable`` signal present" into the CLI's partial exit code (3).
"""

from __future__ import annotations

import json
import tempfile
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from . import SCHEMA_VERSION, envelope
from .config import Config
from .kanban import enumerate_boards, read_board, read_current_slug
from .nodes import node_id
from .sqlite_ro import TEMP_DIR_PREFIX, sweep_stale_temp_dirs

__all__ = [
    "EXIT_OK",
    "EXIT_PARTIAL",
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

GATEWAY_REASON: Final = "gateway collector lands in M1b"
PROFILES_REASON: Final = "profile collector lands in M1b"


@dataclass
class NodeSnapshot:
    """One host's snapshot: node identity, boards and placeholder surfaces."""

    node: dict[str, Any]
    boards: dict[str, dict[str, Any]]
    gateway: dict[str, Any]
    profiles: dict[str, Any]
    config_echo: dict[str, Any]
    home: str
    read_at: int
    schema_version: int = SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "node": self.node,
            "home": self.home,
            "read_at": self.read_at,
            "boards": self.boards,
            "gateway": self.gateway,
            "profiles": self.profiles,
            "config_echo": self.config_echo,
        }

    def to_json(self, *, indent: int | None = None) -> str:
        return json.dumps(self.to_dict(), sort_keys=True, indent=indent)


def collect_local(
    cfg: Config,
    *,
    tmp_root: str | Path | None = None,
    now: int | None = None,
) -> NodeSnapshot:
    """Read the first configured home and assemble a :class:`NodeSnapshot`.

    ``tmp_root`` is the caller-owned scratch directory for SQLite copies; when omitted
    a private, auto-removed temp dir is used. Nothing is written outside it.
    """
    read_at = int(time.time()) if now is None else int(now)
    if tmp_root is None:
        with tempfile.TemporaryDirectory(prefix="fleetwatch-snapshot-") as scratch:
            return _collect(cfg, Path(scratch), read_at)

    root = Path(tmp_root)
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError:
        with tempfile.TemporaryDirectory(prefix="fleetwatch-snapshot-") as scratch:
            return _collect(cfg, Path(scratch), read_at)
    sweep_stale_temp_dirs(root)
    with tempfile.TemporaryDirectory(
        prefix=f"{TEMP_DIR_PREFIX}snapshot-", dir=str(root)
    ) as scratch:
        return _collect(cfg, Path(scratch), read_at)


def iter_envelopes(snapshot: NodeSnapshot) -> Iterator[dict[str, Any]]:
    """Yield every envelope in a snapshot (node, placeholders, board signals)."""
    yield snapshot.node
    yield snapshot.gateway
    yield snapshot.profiles
    for board in snapshot.boards.values():
        for signal in BOARD_SIGNALS:
            yield board[signal]


def envelope_states(snapshot: NodeSnapshot) -> set[str]:
    """Distinct envelope states present in ``snapshot`` (for contract assertions)."""
    return {item["state"] for item in iter_envelopes(snapshot)}


def has_unreachable(snapshot: NodeSnapshot) -> bool:
    """True when at least one signal is ``unreachable`` (CLI partial success)."""
    return any(item["state"] == "unreachable" for item in iter_envelopes(snapshot))


def exit_status(snapshot: NodeSnapshot) -> int:
    """CLI status: 0 when every signal was read, 3 when any is unreachable."""
    return EXIT_PARTIAL if has_unreachable(snapshot) else EXIT_OK


def _collect(cfg: Config, scratch: Path, read_at: int) -> NodeSnapshot:
    home = cfg.homes[0]
    boards: dict[str, dict[str, Any]] = {}
    if home.is_dir():
        for location in enumerate_boards(home):
            data = read_board(
                location,
                tmp_root=scratch,
                copy_small_max_bytes=cfg.poll.copy_small_max_bytes,
                now=read_at,
            )
            boards[location.slug] = {
                "tasks": data.tasks,
                "runs": data.runs,
                "events": data.events,
                "comments": data.comments,
                "freshness": data.freshness,
            }
    return NodeSnapshot(
        node=node_id(home),
        boards=boards,
        gateway=envelope(
            signal="gateway.status",
            value=None,
            state="unknown",
            reason=GATEWAY_REASON,
            read_at=read_at,
        ),
        profiles=envelope(
            signal="profiles.status",
            value=None,
            state="unknown",
            reason=PROFILES_REASON,
            read_at=read_at,
        ),
        config_echo=_safe_config(cfg),
        home=str(home),
        read_at=read_at,
    )


def _safe_config(cfg: Config) -> dict[str, Any]:
    """Config echo with no credentials: no ssh_key, no redaction patterns."""
    return {
        "homes": [str(home) for home in cfg.homes],
        "nodes": [{"name": node.name, "enabled": node.enabled} for node in cfg.nodes],
        "poll": cfg.poll.to_dict(),
        "thresholds": cfg.thresholds.to_dict(),
        "http": cfg.http.to_dict(),
        "redaction": {
            "extra_patterns_count": len(cfg.redaction.extra_patterns),
            "extra_patterns_file": cfg.redaction.extra_patterns_file,
        },
        "boards_dir": str(cfg.homes[0] / "kanban" / "boards"),
        "current_board": read_current_slug(cfg.homes[0]),
    }
