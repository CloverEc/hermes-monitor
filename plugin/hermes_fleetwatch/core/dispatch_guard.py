"""N3 dispatch-guard **collection** (DESIGN §5.7) — detection and reporting only.

Four independent signals, none of which acts on anything:

1. ``claim_without_assign`` — a ``claimed`` event with no prior assignment event while the
   task's ``assignee`` is NULL (reconstructed from ``task_events`` + ``task_runs``).
2. ``auto_decompose`` — tasks created by ``auto-decomposer`` inside the window, with the
   first 20 ids and their parent links (expected count is zero).
3. ``worker_processes`` — **board-claim probes** are the authority: every task with a
   non-NULL ``worker_pid`` or ``claim_lock`` is reported as
   ``{pid, board, task_id, alive, last_heartbeat_at}``, where ``alive`` is a probe-only
   ``os.kill(pid, 0)``. The environment scan (``worker_env``) is *enrichment* only: macOS
   ``ps`` cannot see another process' environment, so that channel reports
   ``unknown`` + ``E_PLATFORM_UNSUPPORTED`` rather than a healthy-looking zero; Linux reads
   ``/proc/<pid>/environ`` read-only. Only pid, age and command *name* are ever reported —
   never a full argv, never an environment dump.
4. ``config_drift`` — the four ``kanban:`` keys that matter, parsed line-by-line from
   ``config.yaml`` without importing YAML; other sections are refused, not read.

Severity, thresholds and alerting are M2's job. Nothing here kills, reclaims or assigns.
"""

from __future__ import annotations

import os
import re
import sqlite3
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from . import envelope
from .config import Config
from .kanban import BoardLocation, enumerate_boards, read_board, rows_of
from .proc import RunFn, run_argv
from .proc import pid_alive as probe_pid_alive
from .redact import redact_text
from .sqlite_ro import read_db, table_has

__all__ = [
    "ASSIGN_EVENT_KINDS",
    "CLAIM_EVENT_KINDS",
    "DRIFT_KEYS",
    "collect_dispatch_guard",
    "parse_kanban_block",
    "parse_ps_env",
]

ASSIGN_EVENT_KINDS: Final[frozenset[str]] = frozenset(
    {"assigned", "assign", "worker_assigned", "assigned_worker"}
)
CLAIM_EVENT_KINDS: Final[frozenset[str]] = frozenset({"claimed", "claim", "claimed_worker"})

DRIFT_KEYS: Final[tuple[str, ...]] = (
    "auto_decompose",
    "dispatch_in_gateway",
    "dispatch_interval_seconds",
    "failure_limit",
)

_BOARD_ENV: Final = "HERMES_KANBAN_BOARD"
RETENTION_KEY: Final = "done_sub_retention_days"  # collected for §5.8; never drift-judged
_KANBAN_HEADER_RE: Final = re.compile(r"^kanban:\s*(?:#.*)?$")
_KEY_RE: Final = re.compile(
    r"^(?P<indent>\s+)(?P<key>"
    + "|".join((*DRIFT_KEYS, RETENTION_KEY))
    + r")\s*:\s*(?P<value>.*?)\s*$"
)


@dataclass(frozen=True)
class ClaimEvidence:
    node: str | None
    board: str
    task_id: str
    ts: int | None
    run_id: int | None
    status: str | None


def collect_dispatch_guard(
    home: str | Path,
    cfg: Config,
    *,
    now: int | None = None,
    tmp_root: str | Path | None = None,
    run: RunFn = run_argv,
    pid_alive: Callable[[int], bool] = probe_pid_alive,
    get_config: Callable[[], Mapping[str, Any]] | None = None,
    since_s: int = 86_400,
    node: str | None = None,
    copy_small_max_bytes: int | None = None,
) -> dict[str, dict[str, Any]]:
    """Collect all four §5.7 signal families for one home (no verdicts)."""
    import time as _time

    read_at = int(_time.time()) if now is None else int(now)
    root = Path(home)
    boards = enumerate_boards(root, scope=cfg.boards) if root.is_dir() else []
    if tmp_root is None:
        return {
            name: envelope(
                signal,
                value=None,
                state="unknown",
                source="kanban boards",
                reason="no tmp_root supplied for SQLite tiers",
                code="E_PARSE",
                read_at=read_at,
            )
            for name, signal in (
                ("claim_without_assign", "dispatch_guard.claim_without_assign"),
                ("auto_decompose", "dispatch_guard.auto_decompose"),
                ("worker_processes", "dispatch_guard.worker_processes"),
                ("worker_env", "dispatch_guard.worker_env"),
                ("config_drift", "dispatch_guard.config_drift"),
            )
        }

    evidence: list[ClaimEvidence] = []
    auto_rows: list[dict[str, Any]] = []
    worker_claims: list[dict[str, Any]] = []
    board_read_failures: list[dict[str, Any]] = []
    board_slugs: list[str] = []
    truncated_events: list[dict[str, Any]] = []
    for board in boards:
        board_slugs.append(board.slug)
        data = read_board(
            board,
            tmp_root=tmp_root,
            limit=20_000,
            now=read_at,
            **(
                {"copy_small_max_bytes": copy_small_max_bytes}
                if copy_small_max_bytes is not None
                else {}
            ),
        )
        if data.tasks["state"] in ("unreachable", "unknown"):
            board_read_failures.append(
                {
                    "board": board.slug,
                    "state": data.tasks["state"],
                    "reason": data.tasks["reason"],
                }
            )
            continue
        tasks = rows_of(data.tasks)
        events = rows_of(data.events)
        events_state = data.events.get("state")
        events_value = data.events.get("value")
        if events_state in ("ok", "empty") and isinstance(events_value, dict):
            if bool(events_value.get("truncated")):
                truncated_events.append(
                    {
                        "board": board.slug,
                        "limit": events_value.get("limit"),
                        "total": events_value.get("total"),
                    }
                )
        evidence.extend(_claims_without_assign(board, tasks, events, node=node))
        auto_rows.extend(_auto_decomposed(board, tasks, since=read_at - max(0, int(since_s))))
        worker_claims.extend(_worker_claims(board, tasks, pid_alive=pid_alive, node=node))
        _attach_parents(board, auto_rows, tasks, tmp_root=tmp_root)

    return {
        "claim_without_assign": _claim_envelope(
            evidence, board_read_failures, read_at, truncated=truncated_events
        ),
        "auto_decompose": _auto_envelope(auto_rows, board_read_failures, read_at),
        "worker_processes": _worker_envelope(
            worker_claims, board_slugs, board_read_failures, read_at=read_at
        ),
        "worker_env": _worker_env_envelope(worker_claims, now=read_at, run=run, node=node),
        "config_drift": collect_dispatch_config(
            root / "config.yaml", read_at=read_at, get_config=get_config
        ),
    }


def _claims_without_assign(
    board: BoardLocation,
    tasks: list[dict[str, Any]],
    events: list[dict[str, Any]],
    *,
    node: str | None,
) -> list[ClaimEvidence]:
    unassigned = {
        str(task["id"]): task
        for task in tasks
        if task.get("id") is not None and task.get("assignee") in (None, "")
    }
    by_task: dict[str, list[dict[str, Any]]] = {}
    for event in events:
        task_id = event.get("task_id")
        if isinstance(task_id, str):
            by_task.setdefault(task_id, []).append(event)
    evidence: list[ClaimEvidence] = []
    for task_id, rows in by_task.items():
        if task_id not in unassigned:
            continue
        ordered = sorted(
            rows,
            key=lambda row: (_as_int(row.get("created_at")) or 0, _as_int(row.get("id")) or 0),
        )
        saw_assign = False
        for event in ordered:
            kind = str(event.get("kind") or "").strip().lower()
            if kind in ASSIGN_EVENT_KINDS:
                saw_assign = True
            elif kind in CLAIM_EVENT_KINDS and not saw_assign:
                evidence.append(
                    ClaimEvidence(
                        node=node,
                        board=redact_text(board.slug),
                        task_id=task_id,
                        ts=_as_int(event.get("created_at")),
                        run_id=_as_int(event.get("run_id")),
                        status=unassigned[task_id].get("status"),
                    )
                )
    evidence.sort(key=lambda item: (item.board, item.ts or 0, item.task_id))
    return evidence


def _auto_decomposed(
    board: BoardLocation, tasks: list[dict[str, Any]], *, since: int
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for task in tasks:
        if task.get("created_by") != "auto-decomposer":
            continue
        created = _as_int(task.get("created_at"))
        if created is not None and created < since:
            continue
        rows.append(
            {
                "board": board.slug,
                "task_id": str(task.get("id")),
                "created_at": created,
                "status": task.get("status"),
                "parent_refs": [],
                "parent_titles": [],
            }
        )
    rows.sort(key=lambda row: (row["created_at"] or 0, row["task_id"]))
    return rows


def _attach_parents(
    board: BoardLocation,
    rows: list[dict[str, Any]],
    tasks: list[dict[str, Any]],
    *,
    tmp_root: str | Path,
) -> None:
    wanted = {row["task_id"] for row in rows if row["board"] == board.slug}
    if not wanted:
        return
    links: dict[str, list[str]] = {}
    with read_db(board.db_path, tmp_root=tmp_root) as db:
        if not db.ok or db.conn is None or not table_has(db.conn, "task_links"):
            return
        try:
            parents = db.conn.execute("SELECT parent_id, child_id FROM task_links").fetchall()
        except sqlite3.Error:
            return
    for parent, child in parents:
        if str(child) in wanted:
            links.setdefault(str(child), []).append(str(parent))
    titles = {
        str(task.get("id")): task.get("title")
        for task in tasks
        if isinstance(task.get("title"), str) and task.get("title")
    }
    for row in rows:
        if row["board"] == board.slug:
            parents = sorted(links.get(row["task_id"], []))
            row["parent_refs"] = parents
            # Parent titles come from the board task rows already in memory: the
            # #auto-decompose:allowed exemption costs no extra read (DESIGN 5.7.2).
            row["parent_titles"] = [titles[parent] for parent in parents if parent in titles]


def _claim_envelope(
    evidence: list[ClaimEvidence],
    failures: list[dict[str, Any]],
    read_at: int,
    *,
    truncated: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    value = {
        "evidence": [
            {
                "node": item.node,
                "board": item.board,
                "task_id": item.task_id,
                "ts": item.ts,
                "run_id": item.run_id,
                "status": item.status,
            }
            for item in evidence
        ],
        "count": len(evidence),
        "board_failures": failures,
    }
    if truncated:
        # A truncated task_events read can hide the older half of a claim/assign
        # sequence.  Reporting ok/empty from a partial history is the classic
        # false-negative, so the channel degrades instead (DESIGN §3.2).
        value["truncated"] = True
        value["truncated_boards"] = truncated
        return envelope(
            "dispatch_guard.claim_without_assign",
            value=value,
            state="stale",
            source="kanban task_events + task_runs",
            reason=(
                "task_events truncated at the row cap on "
                + ", ".join(str(item.get("board")) for item in truncated)
                + ": older claim/assign sequences may be missing, claims are not judged"
            ),
            code="E_STALE_BUDGET",
            read_at=read_at,
        )
    if failures and not evidence:
        return envelope(
            "dispatch_guard.claim_without_assign",
            value=value,
            state="unknown",
            source="kanban task_events + task_runs",
            reason=f"no board could be sequenced: {failures[0]['reason']}",
            code="E_SCHEMA_MISMATCH",
            read_at=read_at,
        )
    if not evidence:
        return envelope(
            "dispatch_guard.claim_without_assign",
            value=value,
            state="empty",
            source="kanban task_events + task_runs",
            reason="zero claim-without-assign sequences across readable boards",
            read_at=read_at,
        )
    return envelope(
        "dispatch_guard.claim_without_assign",
        value=value,
        state="ok",
        source="kanban task_events + task_runs",
        reason=f"{len(evidence)} unassigned claim event(s) collected (rule eval M2)",
        read_at=read_at,
    )


AUTO_DECOMPOSE_ALLOW_MARKER: Final = "#auto-decompose:allowed"


def _auto_exempt(row: dict[str, Any]) -> bool:
    titles = row.get("parent_titles")
    if not isinstance(titles, list):
        return False
    return any(
        AUTO_DECOMPOSE_ALLOW_MARKER in str(title).lower() for title in titles if title is not None
    )


def _auto_envelope(
    rows: list[dict[str, Any]], failures: list[dict[str, Any]], read_at: int
) -> dict[str, Any]:
    exempted = [row for row in rows if _auto_exempt(row)]
    value = {
        "count": len(rows),
        "exempted": len(exempted),
        "effective_count": len(rows) - len(exempted),
        "first_20": rows[:20],
        "board_failures": failures,
        "note": (
            "tasks created_by=auto-decomposer in the window, excluding children of a "
            "parent whose title carries #auto-decompose:allowed (DESIGN §5.7)"
        ),
    }
    if failures and not rows:
        return envelope(
            "dispatch_guard.auto_decompose",
            value=value,
            state="unknown",
            source="kanban tasks.created_by",
            reason=f"no board could be read: {failures[0]['reason']}",
            code="E_SCHEMA_MISMATCH",
            read_at=read_at,
        )
    if not rows:
        return envelope(
            "dispatch_guard.auto_decompose",
            value=value,
            state="empty",
            source="kanban tasks.created_by",
            reason="zero auto-decomposer tasks in the window",
            read_at=read_at,
        )
    return envelope(
        "dispatch_guard.auto_decompose",
        value=value,
        state="ok",
        source="kanban tasks.created_by",
        reason=f"{len(rows)} auto-decomposer task(s) collected (rule eval M2)",
        read_at=read_at,
    )


def _worker_claims(
    board: BoardLocation,
    tasks: list[dict[str, Any]],
    *,
    pid_alive: Callable[[int], bool],
    node: str | None,
) -> list[dict[str, Any]]:
    """Tasks that claim a worker (DESIGN §5.7 item 3 — the authoritative detector)."""
    rows: list[dict[str, Any]] = []
    for task in tasks:
        pid = _as_int(task.get("worker_pid"))
        lock = task.get("claim_lock")
        if pid is None and not lock:
            continue
        rows.append(
            {
                "pid": pid,
                "board": redact_text(board.slug),
                "task_id": task.get("id"),
                "alive": pid_alive(pid) if pid is not None else None,
                "claim_lock": redact_text(str(lock)) if lock else None,
                "status": task.get("status"),
                "last_heartbeat_at": _as_int(task.get("last_heartbeat_at")),
                "worker_started_at": task.get("worker_started_at"),
                "node": node,
            }
        )
    rows.sort(key=lambda row: (row["board"], row["task_id"] or ""))
    return rows


def _worker_envelope(
    claims: list[dict[str, Any]],
    board_slugs: Sequence[str],
    failures: list[dict[str, Any]],
    *,
    read_at: int,
) -> dict[str, Any]:
    known = sorted(set(board_slugs))
    dead_rows = [row for row in claims if row["alive"] is False]
    value = {
        "workers": claims,
        "count": len(claims),
        "dead": dead_rows,
        "known_boards": known,
        "board_failures": failures,
    }
    if failures and not claims:
        return envelope(
            "dispatch_guard.worker_processes",
            value=value,
            state="unreachable",
            source="kanban tasks (worker_pid, claim_lock)",
            reason=f"no board could be probed for workers: {failures[0]['reason']}",
            code="E_NOT_FOUND",
            read_at=read_at,
        )
    if not claims:
        return envelope(
            "dispatch_guard.worker_processes",
            value=value,
            state="empty",
            source="kanban tasks (worker_pid, claim_lock)",
            reason="zero tasks hold a worker_pid or claim_lock across readable boards",
            read_at=read_at,
        )
    dead = len(dead_rows)
    return envelope(
        "dispatch_guard.worker_processes",
        value=value,
        state="ok",
        source="kanban tasks (worker_pid, claim_lock)",
        reason=(
            f"{len(claims)} worker claim(s) probed, {dead} not alive (rule eval M2)"
            if dead
            else f"{len(claims)} worker claim(s) probed, all alive (rule eval M2)"
        ),
        read_at=read_at,
    )


def _worker_env_envelope(
    claims: list[dict[str, Any]],
    *,
    now: int,
    run: RunFn = run_argv,
    node: str | None = None,
) -> dict[str, Any]:
    """Enrichment channel: which processes *bind* a board via their environment.

    This channel is never allowed to answer "no workers healthy": macOS ``ps`` does not
    expose another process' environment, so darwin reports ``unknown`` +
    ``E_PLATFORM_UNSUPPORTED`` instead of a zero-hit ``empty`` (RV-M1 R-B3-4).
    """
    source = "/proc/*/environ" if sys.platform.startswith("linux") else "ps -axeww"
    if sys.platform == "darwin" or not sys.platform.startswith(("linux", "darwin")):
        return envelope(
            "dispatch_guard.worker_env",
            value={
                "processes": [],
                "unmatched": [],
                "enriched": 0,
                "channel": "ps -axeww",
                "node": node,
            },
            state="unknown",
            source="ps -axeww",
            reason=(
                "ps cannot expose another process' environment on "
                f"{sys.platform!r}; board-claim probes are authoritative"
            ),
            code="E_PLATFORM_UNSUPPORTED",
            read_at=now,
        )
    processes, error, source = _scan_process_table(run)
    by_pid = {row["pid"]: row for row in processes}
    enriched = [row for row in claims if row["pid"] in by_pid]
    for row in enriched:
        match = by_pid[row["pid"]]
        row["age_s"] = match.get("age_s")
        row["command_name"] = match.get("command_name")
    value = {
        "processes": processes,
        "unmatched": [],
        "enriched": len(enriched),
        "channel": source,
        "node": node,
    }
    if error is not None:
        return envelope(
            "dispatch_guard.worker_env",
            value=value,
            state="unknown",
            source=source,
            reason=error,
            code="E_PARSE",
            read_at=now,
        )
    if not processes:
        return envelope(
            "dispatch_guard.worker_env",
            value=value,
            state="empty",
            source=source,
            reason="zero processes bind HERMES_KANBAN_BOARD",
            read_at=now,
        )
    return envelope(
        "dispatch_guard.worker_env",
        value=value,
        state="ok",
        source=source,
        reason=f"{len(processes)} process(es) bind HERMES_KANBAN_BOARD (enrichment only)",
        read_at=now,
    )


def _scan_process_table(
    run: RunFn,
) -> tuple[list[dict[str, Any]], str | None, str]:
    # macOS has no /proc; an injected run() also forces the ps path on any host so
    # the scan can be tested deterministically (the real Linux path stays /proc).
    if sys.platform == "darwin" or run is not run_argv:
        rc, out = run(["ps", "-axeww", "-o", "pid=,etime=,command="])
        if rc != 0:
            return [], f"ps exited {rc}", "ps -axeww"
        return parse_ps_env(out), None, "ps -axeww"
    if sys.platform.startswith("linux"):
        processes: list[dict[str, Any]] = []
        try:
            entries = list(Path("/proc").iterdir())
        except OSError as exc:
            return [], f"/proc unreadable: {exc}", "/proc/*/environ"
        for entry in entries:
            if not entry.name.isdigit():
                continue
            pid = int(entry.name)
            try:
                raw = (entry / "environ").read_bytes()
            except OSError:
                continue
            board = _env_value(raw, _BOARD_ENV)
            if board is None:
                continue
            name = _proc_comm(entry)
            processes.append({"pid": pid, "board": board, "age_s": None, "command_name": name})
        return processes, None, "/proc/*/environ"
    return [], f"unsupported platform {sys.platform!r}; process scan skipped", "n/a"


def parse_ps_env(output: str) -> list[dict[str, Any]]:
    """Parse ``ps -axeww -o pid=,etime=,command=`` output for HERMES_KANBAN_BOARD."""
    processes: list[dict[str, Any]] = []
    for line in output.splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) < 3 or not parts[0].isdigit():
            continue
        pid = int(parts[0])
        age_s = _parse_etime(parts[1])
        command = parts[2]
        board = _env_from_command(command, _BOARD_ENV)
        if board is None:
            continue
        name = _command_name(command)
        processes.append({"pid": pid, "board": board, "age_s": age_s, "command_name": name})
    return processes


def _env_from_command(command: str, key: str) -> str | None:
    match = re.search(r"(?:^|\s)" + re.escape(key) + r"=([^\s]+)", command)
    return match.group(1) if match else None


def _env_value(raw: bytes, key: str) -> str | None:
    prefix = key.encode() + b"="
    for chunk in raw.split(b"\0"):
        if chunk.startswith(prefix):
            return chunk[len(prefix) :].decode("utf-8", errors="replace")
    return None


def _proc_comm(proc_dir: Path) -> str:
    try:
        return (proc_dir / "comm").read_text(encoding="utf-8").strip() or "unknown"
    except OSError:
        return "unknown"


def _command_name(command: str) -> str:
    """Basename of the executable only; arguments/env are deliberately dropped."""
    for token in command.split():
        if "=" in token and not token.startswith("/"):
            continue
        stripped = token.strip("\"'")
        if not stripped:
            continue
        return redact_text(os.path.basename(stripped))
    return "unknown"


def _parse_etime(text: str) -> int | None:
    match = re.fullmatch(r"(?:(\d+)-)?(?:(\d+):)?(\d+):(\d+)", text.strip())
    if not match:
        return None
    days = int(match.group(1) or 0)
    hours = int(match.group(2) or 0)
    minutes = int(match.group(3))
    seconds = int(match.group(4))
    return days * 86_400 + hours * 3600 + minutes * 60 + seconds


def collect_dispatch_config(
    config_path: Path,
    *,
    read_at: int,
    get_config: Callable[[], Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Signal 4: ``kanban:`` dispatch keys from config.yaml, no YAML import."""
    source = str(config_path)
    values, error, absent = parse_kanban_block(config_path)
    effective: dict[str, Any] = {}
    effective_error: str | None = None
    if get_config is not None:
        try:
            raw = get_config()
            section = raw.get("kanban") if isinstance(raw, Mapping) else None
            if isinstance(section, Mapping):
                effective = {
                    key: section[key] for key in (*DRIFT_KEYS, RETENTION_KEY) if key in section
                }
        except Exception as exc:  # plugin getter is outside our trust boundary
            effective_error = f"get_config failed: {exc}"

    value = {
        "path": source,
        "exists": config_path.is_file(),
        "file_values": values,
        "effective_values": effective,
        "missing_keys": [key for key in DRIFT_KEYS if key not in values],
        "effective_error": effective_error,
        "note": "collection only; drift verdict is M2",
    }
    if absent:
        return envelope(
            "dispatch_guard.config_drift",
            value=value,
            state="empty",
            source=source,
            reason="no kanban: block in config.yaml",
            read_at=read_at,
        )
    if error is not None:
        return envelope(
            "dispatch_guard.config_drift",
            value=value,
            state="unreachable",
            source=source,
            reason=error,
            code="E_AUTH_DENIED",
            read_at=read_at,
        )
    return envelope(
        "dispatch_guard.config_drift",
        value=value,
        state="ok",
        source=source,
        read_at=read_at,
    )


def parse_kanban_block(path: Path) -> tuple[dict[str, Any], str | None, bool]:
    """Return ``(values, error, absent)`` for the ``kanban:`` block of ``path``.

    Only DRIFT_KEYS plus RETENTION_KEY are recognized; once the block ends the parser
    stops and never touches another section. Values are parsed as bool/int when they
    look like one, otherwise kept as raw strings for M2 to judge. RETENTION_KEY is
    collection-only context for §5.8 retention; it is never drift-judged.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}, None, True
    except (OSError, UnicodeDecodeError) as exc:
        return {}, f"config.yaml unreadable: {exc}", False

    values: dict[str, Any] = {}
    in_block = False
    block_indent: int | None = None
    for raw_line in text.splitlines():
        if not in_block:
            if _KANBAN_HEADER_RE.match(raw_line):
                in_block = True
            continue
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw_line) - len(raw_line.lstrip(" "))
        if indent == 0:
            break  # next top-level section: refuse to read it
        key_match = _KEY_RE.match(raw_line)
        if key_match and (block_indent is None or len(key_match.group("indent")) == block_indent):
            block_indent = len(key_match.group("indent"))
            values[key_match.group("key")] = _parse_scalar(key_match.group("value"))
        elif block_indent is None:
            block_indent = indent
    if not in_block:
        return {}, None, True
    return values, None, False


def _parse_scalar(raw: str) -> Any:
    text = raw.split("#", 1)[0].strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        text = text[1:-1]
    lowered = text.lower()
    if lowered in ("true", "yes", "on"):
        return True
    if lowered in ("false", "no", "off"):
        return False
    if re.fullmatch(r"-?\d+", text):
        return int(text)
    if re.fullmatch(r"-?\d+\.\d+", text):
        return float(text)
    return text


def _as_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str) and value.strip().lstrip("-").isdigit():
        return int(value.strip())
    return None
