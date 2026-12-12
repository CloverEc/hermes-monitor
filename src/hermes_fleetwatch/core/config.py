"""Configuration model (DESIGN §6.4) with strict validation.

``Config`` mirrors the published keys exactly; extra keys and wrong types are
rejected with the offending field path (``poll.interval_s``) so a typo never silently
falls back to a default. ``homes`` is **required and non-empty**: the tool refuses to
guess an implicit ``~/.hermes`` for a non-local node.

JSON loading is core (stdlib). YAML is the adapter's job (M3): ``mcp_server/cli.py``
parses YAML and hands a plain mapping to :func:`Config.from_mapping`.
"""

from __future__ import annotations

import fnmatch
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

__all__ = [
    "BoardScope",
    "Config",
    "ConfigError",
    "HttpCfg",
    "JournalCfg",
    "KanbanCfg",
    "NodeConfig",
    "PollCfg",
    "RedactionCfg",
    "ResourcesCfg",
    "SessionsCfg",
    "ThresholdsCfg",
    "is_literal_board_slug",
    "is_valid_profile_name",
    "literal_board_slugs",
    "load_json_file",
]

#: Grammar of a profile directory name. The session layer re-uses it as a path-safety
#: check, so a name that cannot be a single directory component can never be allowed.
_PROFILE_NAME_RE: Final = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")

#: Grammar of a *literal* kanban board slug (DESIGN §6.7). ``boards.include`` accepts
#: fnmatch patterns for the snapshot, but the dedicated kanban API resolves directories,
#: so it only honours literal slugs. The grammar is one lowercase directory component:
#: no ``/``, no leading ``.`` and therefore no ``..``, and at most 64 characters.
_BOARD_SLUG_RE: Final = re.compile(r"\A[a-z0-9][a-z0-9._-]{0,63}\Z")


def is_valid_profile_name(name: str) -> bool:
    """True when ``name`` is a legal single-component profile directory name."""
    return bool(_PROFILE_NAME_RE.match(name))


def is_literal_board_slug(value: str) -> bool:
    """True when ``value`` can name exactly one directory under ``kanban/boards``."""
    return bool(_BOARD_SLUG_RE.match(value)) and not value.endswith(".")


def literal_board_slugs(
    patterns: Sequence[str], *, path: str = "$.boards.include"
) -> tuple[str, ...]:
    """Validate ``boards.include`` as literal slugs (DESIGN §6.7 scope rule).

    The snapshot keeps fnmatch semantics; the kanban read API must name real
    directories, so a glob, a path separator, an absolute path or ``..`` is a config
    error rather than an empty result. Duplicates collapse in first-seen order.
    """
    seen: dict[str, None] = {}
    for index, pattern in enumerate(patterns):
        if not is_literal_board_slug(pattern):
            raise ConfigError(
                f"{path}[{index}]: {pattern!r} is not a literal board slug "
                "(lowercase [a-z0-9][a-z0-9._-]{0,63}; absolute paths, '/', '..' "
                "and fnmatch patterns are not allowed)"
            )
        seen.setdefault(pattern, None)
    return tuple(seen)


class ConfigError(ValueError):
    """Invalid configuration; the message names the offending field path."""


@dataclass(frozen=True)
class NodeConfig:
    """One ``nodes[]`` entry (DESIGN §6.4)."""

    name: str
    ssh_user: str | None = None
    ssh_key: str | None = None
    enabled: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "ssh_user": self.ssh_user,
            "ssh_key": self.ssh_key,
            "enabled": self.enabled,
        }


@dataclass(frozen=True)
class PollCfg:
    """Poll cadence and read limits (DESIGN §6.4)."""

    interval_s: int = 60
    stale_factor: float = 2.0
    ssh_timeout_s: float = 8.0
    copy_small_max_bytes: int = 33_554_432

    def to_dict(self) -> dict[str, Any]:
        return {
            "interval_s": self.interval_s,
            "stale_factor": self.stale_factor,
            "ssh_timeout_s": self.ssh_timeout_s,
            "copy_small_max_bytes": self.copy_small_max_bytes,
        }


@dataclass(frozen=True)
class ThresholdsCfg:
    """Rule thresholds (DESIGN §6.4); every key is explicit and every key is consumed.

    [RV-M2 M2-M5] keys that had no consumer were removed rather than left as dead
    config: ``run_stall_s``, ``goal_wait_timeout_s``, ``event_gap_s`` and
    ``aggressive_cleanup_older_than_hours`` (no DESIGN clause names a detector for
    them), plus ``ticker_silent_s``, which duplicated the §6.4 ``cron_heartbeat_s``
    bound for the cron ticker rule.
    """

    #: Gateway liveness freshness budget (M1 gateway collector), not the claim heartbeat.
    heartbeat_stall_s: int = 300
    #: DESIGN §4.1/§6.4: claim heartbeat older than this is a stale worker (core default).
    heartbeat_stale_s: int = 3600
    #: DESIGN §4.1: dispatcher claim staleness before a claim may be reclaimed.
    claim_stale_s: int = 14_400
    #: DESIGN §5.4: active goal/loop with no turn for longer than this is stalled.
    goal_stall_s: int = 900
    #: DESIGN §5.4/§6.4: loop ticker bound. A `/loop` at least three ticks overdue is
    #: stalled ([RV-M2 M2-M5] wired; was an unconsumed key). m2d-02: boundary is >=.
    loop_ticker_s: int = 200
    #: DESIGN §5.5/§6.4: cron ticker heartbeat silence bound (`ticker_silent`).
    cron_heartbeat_s: int = 200
    #: DESIGN §5.5: longest a cron script may legitimately run (upstream
    #: `cron.script_timeout_seconds`, default 3600). Term of the missed-run reclaim
    #: window `max(3 x job timeout, script timeout, 7200)` so a long script is not
    #: reported missed.
    cron_script_timeout_s: int = 3600
    #: DESIGN §5.4: `_MAX_BARRIER_WAIT_S` — longest legitimate wait-barrier.
    barrier_wait_s: int = 1800
    #: DESIGN §5.4: `waiting_until` past + this grace before `wait_barrier_expired`.
    barrier_grace_s: int = 120
    resume_grace_polls: int = 2
    #: DESIGN §6.4 [RV-M2 M2-M5]: fire `spawn_failed` once a task's consecutive
    #: failed/crashed runs reach this count (kanban `failure_limit`).
    failure_limit: int = 2
    #: DESIGN §5.7 [RV-M2 M2-M5]: a task blocked this long, where the block kind is
    #: not an explicit await of a human/peer, is stuck. Supersedes `stuck_blocked_h`.
    blocked_stale_s: int = 86_400
    aggressive: bool = False
    #: DESIGN §5.8: overrides the board's `done_sub_retention_days` (fallback
    #: `DONE_RETENTION_DAYS`) in the `worktree_orphan` retention judgment.
    orphan_retention_override_days: int | None = None
    reclaim_storm_per_10min: int = 5
    worker_pid_trust: bool = True
    #: M3.1b (DESIGN §6.5) — the agent verdict window. Scoped to the derived
    #: ``fleet_status`` agent rows on purpose: the M2 findings still read
    #: ``goal_stall_s``/``barrier_grace_s`` (§5.4/§6.4 pin those at 900/120), and
    #: changing them here would silently move every shipped finding boundary.
    #: How far back a session may have been active and still be an agent candidate.
    #: Must stay well above ``agent_stop_s``: an idle window narrower than the stop proof
    #: would drop ``stopped`` rows before they could ever be reported.
    agent_activity_window_s: int = 86400
    #: Zero activity evidence for longer than this is proof nothing should run (R4).
    agent_stop_s: int = 3600
    #: Agent-layer goal idle bound (R1a); stricter than a live turn is not required here.
    agent_goal_stall_s: int = 3600
    #: Agent-layer wait-barrier grace (R1b/R2c).
    agent_barrier_grace_s: int = 200
    #: Hard cap on agent rows per node; ``agents_truncated`` says when it bit.
    agents_limit: int = 200

    def __post_init__(self) -> None:
        #: FM-31f (review L1): a limit below 1 either silently clips every row off the
        #: page or (negative) inverts the slice and keeps it. A page holds >= 1 row.
        if self.agents_limit < 1:
            raise ConfigError("$.thresholds.agents_limit must be >= 1")

    def to_dict(self) -> dict[str, Any]:
        return {
            "heartbeat_stall_s": self.heartbeat_stall_s,
            "heartbeat_stale_s": self.heartbeat_stale_s,
            "claim_stale_s": self.claim_stale_s,
            "goal_stall_s": self.goal_stall_s,
            "loop_ticker_s": self.loop_ticker_s,
            "cron_heartbeat_s": self.cron_heartbeat_s,
            "cron_script_timeout_s": self.cron_script_timeout_s,
            "barrier_wait_s": self.barrier_wait_s,
            "barrier_grace_s": self.barrier_grace_s,
            "resume_grace_polls": self.resume_grace_polls,
            "failure_limit": self.failure_limit,
            "blocked_stale_s": self.blocked_stale_s,
            "aggressive": self.aggressive,
            "orphan_retention_override_days": self.orphan_retention_override_days,
            "reclaim_storm_per_10min": self.reclaim_storm_per_10min,
            "worker_pid_trust": self.worker_pid_trust,
            "agent_activity_window_s": self.agent_activity_window_s,
            "agent_stop_s": self.agent_stop_s,
            "agent_goal_stall_s": self.agent_goal_stall_s,
            "agent_barrier_grace_s": self.agent_barrier_grace_s,
            "agents_limit": self.agents_limit,
        }


@dataclass(frozen=True)
class ResourcesCfg:
    """Resource-collection knobs (DESIGN §5.6, M2b [OW]).

    Owner mandate 2026-12-09: CPU, memory and disk-free must be surfaced. These are
    collection budgets, not detector thresholds: a disk below the minimum flips
    ``resources.disk.value.below_minimum`` (the envelope stays ``ok``) because DESIGN
    §5.6 names no detector id for it; resource *findings* land in M3 or per DESIGN.
    """

    #: Warn when a home's volume has less than this many bytes free (default 5 GiB).
    disk_free_min_bytes: int = 5 * 1024**3
    #: Warn when free space is below this fraction of the volume (default 5 %).
    min_free_percent: float = 5.0
    #: Reuse an in-memory subtree-size result for this long (never written to disk).
    du_cache_ttl_s: int = 300
    #: Hard cap on filesystem entries visited per ``du`` walk (~17 GB trees observed).
    du_max_entries: int = 200_000

    def __post_init__(self) -> None:
        if self.disk_free_min_bytes < 0:
            raise ConfigError("$.resources.disk_free_min_bytes must be >= 0")
        if not 0.0 <= self.min_free_percent <= 100.0:
            raise ConfigError("$.resources.min_free_percent must be between 0 and 100")
        if self.du_cache_ttl_s < 0:
            raise ConfigError("$.resources.du_cache_ttl_s must be >= 0")
        if self.du_max_entries <= 0:
            raise ConfigError("$.resources.du_max_entries must be > 0")

    def to_dict(self) -> dict[str, Any]:
        return {
            "disk_free_min_bytes": self.disk_free_min_bytes,
            "min_free_percent": self.min_free_percent,
            "du_cache_ttl_s": self.du_cache_ttl_s,
            "du_max_entries": self.du_max_entries,
        }


@dataclass(frozen=True)
class JournalCfg:
    """Journal/rotation knobs (DESIGN §6.4); writable only in tool state, never Hermes."""

    path: str = ""
    daily_retention_days: int = 14
    node_timeout_s: int = 10

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "daily_retention_days": self.daily_retention_days,
            "node_timeout_s": self.node_timeout_s,
        }


@dataclass(frozen=True)
class HttpCfg:
    """Local listener for the MCP StreamableHTTP surface (DESIGN §6.2, §6.4).

    ``enabled`` is false by default: stdio is the always-available transport and a
    listening socket is opt-in. ``auth_env`` names the environment variable holding the
    bearer token; the token itself is never written to config, logs or a file, and
    ``auth.json`` is never read (§6.2). Binding a non-loopback ``host`` requires that
    variable to be set — see ``hermes_fleetwatch.mcp_server.auth``.
    """

    enabled: bool = False
    host: str = "127.0.0.1"
    port: int = 8765
    auth_env: str = "HERMES_FLEETWATCH_TOKEN"

    def __post_init__(self) -> None:
        if not 1 <= self.port <= 65535:
            raise ConfigError(f"$.http.port must be 1-65535, got {self.port}")
        if not self.host:
            raise ConfigError("$.http.host must not be empty")
        if not self.auth_env:
            raise ConfigError("$.http.auth_env must not be empty")

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "host": self.host,
            "port": self.port,
            "auth_env": self.auth_env,
        }


@dataclass(frozen=True)
class RedactionCfg:
    """Extra redaction patterns on top of the built-in set."""

    extra_patterns: tuple[str, ...] = ()
    extra_patterns_file: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "extra_patterns": list(self.extra_patterns),
            "extra_patterns_file": self.extra_patterns_file,
        }


@dataclass(frozen=True)
class LogsCfg:
    """Shared-log sampling policy (Q1b C1).

    ``scrub_shared_ids`` defaults **on**: a root/shared log line can mix an allowed
    profile's attribution with a hidden profile's session/goal id, so the sample text
    rewrites bare id-shaped tokens to ``<id:scrubbed>``.  Per-profile logs, already gated
    by the allowlist, are untouched.  Set ``false`` to restore verbatim samples.
    """

    scrub_shared_ids: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {"scrub_shared_ids": self.scrub_shared_ids}


@dataclass(frozen=True)
class SessionsCfg:
    """Session-history read scope and budgets (DESIGN §5.9, §6.4, M3a).

    ``allow_profiles`` is an **allowlist, empty by default**: a profile that is not
    named here is never resolved to a path and never opened, so the four session tools
    cannot reach a co-tenant's history by accident. Names are checked against the
    profile-directory grammar at load time; a name that cannot be a directory can never
    be allowed.
    """

    allow_profiles: tuple[str, ...] = ()
    default_limit: int = 30
    max_limit: int = 100
    max_message_chars: int = 4000
    response_budget_bytes: int = 65536

    def __post_init__(self) -> None:
        if not 1 <= self.default_limit <= self.max_limit:
            raise ConfigError("$.sessions.default_limit must be >= 1 and <= max_limit")
        #: DESIGN §5.9 rule 1 fixes the hard ceiling at 100; a config cannot raise it.
        if not 1 <= self.max_limit <= 100:
            raise ConfigError("$.sessions.max_limit must be between 1 and 100")
        if not 1 <= self.max_message_chars <= 100_000:
            raise ConfigError("$.sessions.max_message_chars must be between 1 and 100000")
        if not 1024 <= self.response_budget_bytes <= 262_144:
            raise ConfigError("$.sessions.response_budget_bytes must be between 1024 and 262144")
        for name in self.allow_profiles:
            if not is_valid_profile_name(name):
                raise ConfigError(
                    f"$.sessions.allow_profiles: {name!r} is not a valid profile name "
                    "(letters, digits, '.', '_', '-'; must start alphanumeric)"
                )

    def to_dict(self) -> dict[str, Any]:
        return {
            "allow_profiles": list(self.allow_profiles),
            "default_limit": self.default_limit,
            "max_limit": self.max_limit,
            "max_message_chars": self.max_message_chars,
            "response_budget_bytes": self.response_budget_bytes,
        }


#: Upper bound for ``kanban.comment_body_budget_bytes`` (1 MiB). A larger value is
#: clamped down silently so a misconfiguration cannot effectively disable the budget.
MAX_COMMENT_BODY_BUDGET_BYTES: Final = 1_048_576


@dataclass(frozen=True)
class KanbanCfg:
    """Dedicated kanban read API switch and budgets (DESIGN §6.7.5, M3.2).

    ``enabled=True`` by default is the approved S5 decision: the family ships advertised,
    and ``false`` makes every call answer ``unknown``/``E_KANBAN_DISABLED`` instead of
    hiding the capability.

    Comment bodies are **opt-in**: ``include_comment_body=False`` is the default, so a
    comment page carries ``body_chars``/``has_body`` but never the text unless the caller
    asks for it. Those two fields are content-derived metadata (length and existence),
    not body text, and are safe to expose in default mode. When bodies are requested, at
    most ``comment_body_budget_bytes`` characters of (redacted, per-comment-capped) body
    text are returned per call and each body is capped at ``max_comment_chars``.
    ``comment_page_limit`` is the default page size for comment listing; an explicit
    ``limit`` argument is still honoured (up to the module hard ceiling). The budget does
    *not* need to be at least ``max_comment_chars``: a single body larger than the whole
    budget is delivered whole (never partially) and the page stops after it, so callers
    always make progress.

    ``comment_body_budget_bytes`` is clamped down to
    :data:`MAX_COMMENT_BODY_BUDGET_BYTES` (1 MiB). The clamp is silent and only ever
    shrinks: a larger configured value cannot switch the budget off, mirroring how
    ``comment_page_limit`` is capped at the module limit.
    """

    enabled: bool = True
    include_comment_body: bool = False
    comment_page_limit: int = 20
    comment_body_budget_bytes: int = 32768
    max_comment_chars: int = 4000

    def __post_init__(self) -> None:
        if not isinstance(self.enabled, bool):
            raise ConfigError("$.kanban.enabled must be a boolean")
        if not isinstance(self.include_comment_body, bool):
            raise ConfigError("$.kanban.include_comment_body must be a boolean")
        for name in ("comment_page_limit", "comment_body_budget_bytes", "max_comment_chars"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ConfigError(f"$.kanban.{name} must be >= 1")
        if self.comment_body_budget_bytes > MAX_COMMENT_BODY_BUDGET_BYTES:
            object.__setattr__(self, "comment_body_budget_bytes", MAX_COMMENT_BODY_BUDGET_BYTES)

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "include_comment_body": self.include_comment_body,
            "comment_page_limit": self.comment_page_limit,
            "comment_body_budget_bytes": self.comment_body_budget_bytes,
            "max_comment_chars": self.max_comment_chars,
        }


@dataclass(frozen=True)
class BoardScope:
    """Which kanban boards may be surfaced at all (DESIGN §6.4, RV-M1 R-B4-1).

    ``include`` is a list of fnmatch-style slug patterns and is **empty by default**:
    a board that is not explicitly named here is never read, counted, or echoed, so a
    co-tenant's boards cannot leak into a snapshot by accident. ``exclude`` subtracts
    from the allowlist and wins over an include match.

    "Echoed" covers request filters as well as data (m3s-M1): a tool that takes a ``board``
    parameter suppresses the echoed slug when it is out of scope, so the response never
    confirms that an out-of-scope board name was recognised — mirroring how
    :func:`core.snapshot._safe_config` withholds an out-of-scope current-board pointer.
    """

    include: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()

    def matches(self, slug: str) -> bool:
        if not any(fnmatch.fnmatchcase(slug, pattern) for pattern in self.include):
            return False
        return not any(fnmatch.fnmatchcase(slug, pattern) for pattern in self.exclude)

    def to_dict(self) -> dict[str, Any]:
        return {"include": list(self.include), "exclude": list(self.exclude)}


@dataclass(frozen=True)
class Config:
    """Validated fleet configuration (DESIGN §6.4)."""

    homes: tuple[Path, ...]
    nodes: tuple[NodeConfig, ...] = ()
    boards: BoardScope = field(default_factory=BoardScope)
    poll: PollCfg = field(default_factory=PollCfg)
    thresholds: ThresholdsCfg = field(default_factory=ThresholdsCfg)
    resources: ResourcesCfg = field(default_factory=ResourcesCfg)
    journal: JournalCfg = field(default_factory=JournalCfg)
    http: HttpCfg = field(default_factory=HttpCfg)
    redaction: RedactionCfg = field(default_factory=RedactionCfg)
    logs: LogsCfg = field(default_factory=LogsCfg)
    sessions: SessionsCfg = field(default_factory=SessionsCfg)
    kanban: KanbanCfg = field(default_factory=KanbanCfg)

    def to_dict(self) -> dict[str, Any]:
        return {
            "homes": [str(home) for home in self.homes],
            "nodes": [node.to_dict() for node in self.nodes],
            "boards": self.boards.to_dict(),
            "poll": self.poll.to_dict(),
            "thresholds": self.thresholds.to_dict(),
            "resources": self.resources.to_dict(),
            "journal": self.journal.to_dict(),
            "http": self.http.to_dict(),
            "redaction": self.redaction.to_dict(),
            "logs": self.logs.to_dict(),
            "sessions": self.sessions.to_dict(),
            "kanban": self.kanban.to_dict(),
        }

    def to_json(self, *, indent: int | None = None) -> str:
        return json.dumps(self.to_dict(), sort_keys=True, indent=indent)

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> Config:
        """Validate ``data`` into a ``Config``; raise :class:`ConfigError` on bad input."""
        _ensure_mapping(data, "$")
        _reject_unknown(data, _CONFIG_KEYS, "$")

        homes_raw = data.get("homes", _MISSING)
        if homes_raw is _MISSING:
            raise ConfigError("$.homes is required (refusing to assume an implicit HERMES_HOME)")
        homes = _path_list(homes_raw, "$.homes")
        if not homes:
            raise ConfigError("$.homes must contain at least one HERMES_HOME path")

        nodes = _parse_nodes(data.get("nodes", []))

        return cls(
            homes=tuple(homes),
            nodes=tuple(nodes),
            boards=_parse_section(BoardScope, data.get("boards", {}), "boards"),
            poll=_parse_section(PollCfg, data.get("poll", {}), "poll"),
            thresholds=_parse_section(ThresholdsCfg, data.get("thresholds", {}), "thresholds"),
            resources=_parse_section(ResourcesCfg, data.get("resources", {}), "resources"),
            journal=_parse_section(JournalCfg, data.get("journal", {}), "journal"),
            http=_parse_section(HttpCfg, data.get("http", {}), "http"),
            redaction=_parse_section(RedactionCfg, data.get("redaction", {}), "redaction"),
            logs=_parse_section(LogsCfg, data.get("logs", {}), "logs"),
            sessions=_parse_section(SessionsCfg, data.get("sessions", {}), "sessions"),
            kanban=_parse_section(KanbanCfg, data.get("kanban", {}), "kanban"),
        )


def load_json_file(path: str | Path) -> Config:
    """Read and validate a JSON config file (YAML lives in the M3 adapter)."""
    config_path = Path(path)
    try:
        text = config_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"cannot read config {config_path}: {exc}") from exc
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ConfigError(f"invalid JSON in {config_path}: {exc}") from exc
    if not isinstance(data, Mapping):
        raise ConfigError(f"config {config_path} must be a JSON object")
    return Config.from_mapping(data)


# --- validation helpers -------------------------------------------------------------

_MISSING: Final = object()

_CONFIG_KEYS: Final = (
    "homes",
    "nodes",
    "boards",
    "poll",
    "thresholds",
    "resources",
    "journal",
    "http",
    "redaction",
    "logs",
    "sessions",
    "kanban",
)
_NODE_KEYS: Final = ("name", "ssh_user", "ssh_key", "enabled")
_POLL_KEYS: Final = ("interval_s", "stale_factor", "ssh_timeout_s", "copy_small_max_bytes")
_THRESHOLD_KEYS: Final = (
    "heartbeat_stall_s",
    "heartbeat_stale_s",
    "claim_stale_s",
    "goal_stall_s",
    "loop_ticker_s",
    "cron_heartbeat_s",
    "cron_script_timeout_s",
    "barrier_wait_s",
    "barrier_grace_s",
    "resume_grace_polls",
    "failure_limit",
    "blocked_stale_s",
    "aggressive",
    "orphan_retention_override_days",
    "reclaim_storm_per_10min",
    "worker_pid_trust",
    "agent_activity_window_s",
    "agent_stop_s",
    "agent_goal_stall_s",
    "agent_barrier_grace_s",
    "agents_limit",
)
_JOURNAL_KEYS: Final = ("path", "daily_retention_days", "node_timeout_s")
_LOGS_KEYS: Final = ("scrub_shared_ids",)
_RESOURCES_KEYS: Final = (
    "disk_free_min_bytes",
    "min_free_percent",
    "du_cache_ttl_s",
    "du_max_entries",
)
_HTTP_KEYS: Final = ("enabled", "host", "port", "auth_env")
_REDACTION_KEYS: Final = ("extra_patterns", "extra_patterns_file")
_BOARD_KEYS: Final = ("include", "exclude")
_SESSIONS_KEYS: Final = (
    "allow_profiles",
    "default_limit",
    "max_limit",
    "max_message_chars",
    "response_budget_bytes",
)
_KANBAN_KEYS: Final = (
    "enabled",
    "include_comment_body",
    "comment_page_limit",
    "comment_body_budget_bytes",
    "max_comment_chars",
)
_SECTION_KEYS: Final = {
    "boards": _BOARD_KEYS,
    "poll": _POLL_KEYS,
    "thresholds": _THRESHOLD_KEYS,
    "resources": _RESOURCES_KEYS,
    "journal": _JOURNAL_KEYS,
    "http": _HTTP_KEYS,
    "redaction": _REDACTION_KEYS,
    "logs": _LOGS_KEYS,
    "sessions": _SESSIONS_KEYS,
    "kanban": _KANBAN_KEYS,
}
#: Fields whose value is a list/tuple rather than a scalar; validated separately.
_LIST_FIELDS: Final = frozenset({"extra_patterns", "include", "exclude", "allow_profiles"})


def _ensure_mapping(value: Any, path: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ConfigError(f"{path} must be an object, got {type(value).__name__}")
    return value


def _reject_unknown(data: Mapping[str, Any], allowed: Sequence[str], path: str) -> None:
    unknown = sorted(str(key) for key in data if key not in allowed)
    if unknown:
        raise ConfigError(f"{path} has unknown key(s): {', '.join(unknown)}")


def _path_list(value: Any, path: str) -> list[Path]:
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        raise ConfigError(f"{path} must be a list of paths")
    homes: list[Path] = []
    for index, entry in enumerate(value):
        if not isinstance(entry, str) or not entry.strip():
            raise ConfigError(f"{path}[{index}] must be a non-empty string")
        homes.append(Path(entry).expanduser())
    return homes


def _parse_nodes(value: Any) -> list[NodeConfig]:
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        raise ConfigError("$.nodes must be a list")
    nodes: list[NodeConfig] = []
    for index, entry in enumerate(value):
        path = f"$.nodes[{index}]"
        mapping = _ensure_mapping(entry, path)
        _reject_unknown(mapping, _NODE_KEYS, path)
        name = mapping.get("name", _MISSING)
        if name is _MISSING:
            raise ConfigError(f"{path}.name is required")
        nodes.append(
            NodeConfig(
                name=_str(name, f"{path}.name"),
                ssh_user=_opt_str(mapping.get("ssh_user"), f"{path}.ssh_user"),
                ssh_key=_opt_str(mapping.get("ssh_key"), f"{path}.ssh_key"),
                enabled=_bool(mapping.get("enabled", True), f"{path}.enabled"),
            )
        )
    return nodes


def _parse_section(cls: type[Any], value: Any, section: str) -> Any:
    """Validate a nested config section against ``cls``'s field annotations."""
    path = f"$.{section}"
    mapping = _ensure_mapping(value, path)
    _reject_unknown(mapping, _SECTION_KEYS[section], path)
    kwargs: dict[str, Any] = {}
    annotations = cls.__dataclass_fields__
    for name, spec in annotations.items():
        field_path = f"{path}.{name}"
        if name not in mapping:
            continue
        raw = mapping[name]
        if name in _LIST_FIELDS:
            kwargs[name] = _str_tuple(raw, field_path)
        elif spec.type in ("int", int):
            kwargs[name] = _int(raw, field_path)
        elif spec.type in ("int | None", "Optional[int]"):
            kwargs[name] = None if raw is None else _int(raw, field_path)
        elif spec.type in ("float", float):
            kwargs[name] = _float(raw, field_path)
        elif spec.type in ("bool", bool):
            kwargs[name] = _bool(raw, field_path)
        elif spec.type in ("str | None", "Optional[str]"):
            kwargs[name] = _opt_str(raw, field_path)
        else:
            kwargs[name] = _str(raw, field_path)
    try:
        return cls(**kwargs)
    except TypeError as exc:  # pragma: no cover - generated only by a code/spec drift
        raise ConfigError(f"{path}: {exc}") from exc


def _int(value: Any, path: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"{path} must be an integer, got {type(value).__name__}")
    return value


def _float(value: Any, path: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(f"{path} must be a number, got {type(value).__name__}")
    return float(value)


def _bool(value: Any, path: str) -> bool:
    if not isinstance(value, bool):
        raise ConfigError(f"{path} must be a boolean, got {type(value).__name__}")
    return value


def _str(value: Any, path: str) -> str:
    if not isinstance(value, str):
        raise ConfigError(f"{path} must be a string, got {type(value).__name__}")
    return value


def _opt_str(value: Any, path: str) -> str | None:
    return None if value is None else _str(value, path)


def _str_tuple(value: Any, path: str) -> tuple[str, ...]:
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        raise ConfigError(f"{path} must be a list of strings")
    out: list[str] = []
    for index, entry in enumerate(value):
        if not isinstance(entry, str):
            raise ConfigError(f"{path}[{index}] must be a string")
        out.append(entry)
    return tuple(out)
