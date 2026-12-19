"""§6.3 tool schemas: the published surface must match the normative tool list."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

SCHEMA_DIR = Path(__file__).resolve().parents[1] / "src" / "hermes_fleetwatch" / "schema"

TOOLS = (
    "fleet_status",
    "fleet_nodes",
    "fleet_board_snapshot",
    "fleet_stalls",
    "fleet_resources",
    "fleet_dispatch_guard",
    "fleet_worktrees",
)

#: M3b whole-document tools exposed by the MCP server (§6.2). They read the fleet as one
#: document, so they take no node/board/since/limit quartet.
MCP_DOC_TOOLS = (
    "fleet_snapshot",
    "fleet_findings",
)

#: FM-35 self-identity tool. Server-scoped like the whole-document tools — it reads the running
#: process, not the fleet — and therefore also takes no parameters at all.
IDENTITY_TOOLS = ("fleet_info",)

#: M3a session-history tools (DESIGN §5.9). They are profile-scoped rather than
#: node/board-scoped, so they declare their own required parameters.
SESSION_TOOLS = (
    "fleet_sessions",
    "fleet_session_messages",
    "fleet_session_search",
    "fleet_session_relations",
)

#: M3.4 usage/inventory tools (DESIGN §6.6). They aggregate over permit-listed profile DBs
#: and deliberately take no board parameter.
USAGE_TOOLS = (
    "fleet_usage",
    "fleet_agents",
)

#: M3.4b provider tools (DESIGN §6.6.4/§6.6.7). Same profile scoping as the usage tools, but
#: they read config.yaml first and never declare a window or a board.
PROVIDER_TOOLS = (
    "fleet_providers",
    "fleet_provider_limits",
)

#: FM-32a.4 kanban tools. ``fleet_boards`` is the allowlist inventory (no arguments at
#: all); ``fleet_tasks`` is board-scoped with offset paging and the 500-row cap. Neither
#: takes the node/board/since/limit quartet: the allowlist replaces the "every board"
#: default, and offset paging replaces opaque cursors. ``fleet_task_detail`` names one task
#: (board + task_id, no paging) and ``fleet_workers`` scopes open claims by board/profile
#: with the same 500-row cap.
KANBAN_TOOLS = (
    "fleet_boards",
    "fleet_tasks",
    "fleet_task_detail",
    "fleet_task_comments",
    "fleet_task_events",
    "fleet_workers",
)


#: Every published tool descriptor, in one tuple for the schema sweeps below.
ALL_TOOLS = (
    TOOLS
    + SESSION_TOOLS
    + USAGE_TOOLS
    + PROVIDER_TOOLS
    + KANBAN_TOOLS
    + MCP_DOC_TOOLS
    + IDENTITY_TOOLS
)

#: M5c additive optional Hub-routing ``node_key`` parameter carriers (7 v1.0 kinds and
#: 4 v1.1 listing kinds). All must accept an explicit JSON ``null`` as ``str | None``.
NODE_KEY_TOOLS = (
    "fleet_task_detail",
    "fleet_task_comments",
    "fleet_task_events",
    "fleet_sessions",
    "fleet_session_messages",
    "fleet_session_search",
    "fleet_session_relations",
    "fleet_boards",
    "fleet_tasks",
    "fleet_agents",
    "fleet_workers",
)


def _load(name: str) -> dict:
    return json.loads((SCHEMA_DIR / f"{name}.json").read_text(encoding="utf-8"))


#: Not a tool descriptor: the config reference schema (docs/config.md, m2d-06).
CONFIG_SCHEMA = "fleetwatch-config.schema"


def test_exactly_the_tool_list_exists() -> None:
    assert {path.stem for path in SCHEMA_DIR.glob("*.json")} == (
        set(TOOLS)
        | set(SESSION_TOOLS)
        | set(USAGE_TOOLS)
        | set(PROVIDER_TOOLS)
        | set(KANBAN_TOOLS)
        | set(MCP_DOC_TOOLS)
        | set(IDENTITY_TOOLS)
        | {CONFIG_SCHEMA}
    )


def test_envelope_schema_exists() -> None:
    assert (SCHEMA_DIR / "core" / "envelope.schema.json").is_file()


@pytest.mark.parametrize("name", ALL_TOOLS)
def test_tool_schema_parses(name: str) -> None:
    doc = _load(name)
    assert doc["name"] == name
    assert doc["description"]
    assert doc["inputSchema"]["type"] == "object"


#: ``fleet_status`` reads the present, so a ``since`` window would be a lie: it declares the
#: scope filters it can honour (node/board/limit) and nothing else. Every other tool is
#: history-shaped and must accept all four.
HISTORY_TOOLS = [name for name in TOOLS if name != "fleet_status"]


@pytest.mark.parametrize("name", HISTORY_TOOLS)
def test_tool_schema_declares_common_params(name: str) -> None:
    props = _load(name)["inputSchema"]["properties"]
    for param in ("node", "board", "since", "limit"):
        assert param in props


def test_status_schema_declares_only_what_it_honours() -> None:
    props = _load("fleet_status")["inputSchema"]["properties"]
    assert set(props) == {"node", "board", "limit"}


@pytest.mark.parametrize("name", ALL_TOOLS)
def test_tool_output_schema_refs_envelope(name: str) -> None:
    assert _load(name)["outputSchema"] == {"$ref": "core/envelope.schema.json"}


@pytest.mark.parametrize("name", ALL_TOOLS)
def test_tool_payload_keys_documented(name: str) -> None:
    doc = _load(name)
    assert doc["x-payload-keys"]
    assert len(set(doc["x-payload-keys"])) == len(doc["x-payload-keys"])


def test_task_detail_requires_task_id() -> None:
    schema = _load("fleet_task_detail")["inputSchema"]
    assert "task_id" in schema["properties"]
    assert set(schema["required"]) == {"board", "task_id"}


def test_board_snapshot_requires_board() -> None:
    assert _load("fleet_board_snapshot")["inputSchema"]["required"] == ["board"]


def test_status_payload_covers_every_section() -> None:
    keys = set(_load("fleet_status")["x-payload-keys"])
    expected = {
        "node",
        "boards",
        "gateway",
        "profiles",
        "goals",
        "loops",
        "cron",
        "dispatch_guard",
        "worktrees",
        "logs",
        "resources",
    }
    assert expected <= keys


def test_dispatch_payload_keys_match_collector() -> None:
    assert set(_load("fleet_dispatch_guard")["x-payload-keys"]) == {
        "claim_without_assign",
        "auto_decompose",
        "worker_processes",
        "config_drift",
    }


def test_worktrees_payload_key() -> None:
    assert _load("fleet_worktrees")["x-payload-keys"] == ["worktrees"]


def test_envelope_schema_is_valid_json_schema() -> None:
    doc = json.loads((SCHEMA_DIR / "core" / "envelope.schema.json").read_text(encoding="utf-8"))
    assert doc["$schema"].endswith("2020-12/schema")
    assert doc["type"] == "object"
    assert set(doc["properties"]["state"]["enum"]) == {
        "ok",
        "stale",
        "unreachable",
        "empty",
        "unknown",
    }
    assert doc["required"] == [
        "signal",
        "value",
        "source",
        "read_at",
        "schema_version",
        "state",
        "reason",
    ]


def test_non_ok_states_require_code() -> None:
    doc = json.loads((SCHEMA_DIR / "core" / "envelope.schema.json").read_text(encoding="utf-8"))
    assert doc["allOf"][0]["then"]["required"] == ["code"]


@pytest.mark.parametrize("name", SESSION_TOOLS)
def test_session_tools_require_profile(name: str) -> None:
    schema = _load(name)["inputSchema"]
    assert schema["properties"]["profile"]["type"] == "string"
    assert "profile" in schema["required"]
    assert schema["additionalProperties"] is False


@pytest.mark.parametrize(
    "name", ("fleet_sessions", "fleet_session_messages", "fleet_session_search")
)
def test_session_tools_cap_limit_at_100(name: str) -> None:
    # §5.9 rule 1 fixes the hard ceiling; a schema must not advertise more.
    assert _load(name)["inputSchema"]["properties"]["limit"]["maximum"] == 100


def test_session_messages_requires_session_and_documents_tools() -> None:
    schema = _load("fleet_session_messages")["inputSchema"]
    assert set(schema["required"]) == {"profile", "session"}
    assert "tools" in schema["properties"]


def test_session_search_requires_query() -> None:
    schema = _load("fleet_session_search")["inputSchema"]
    assert set(schema["required"]) == {"profile", "query"}


def test_session_relations_is_minimal() -> None:
    schema = _load("fleet_session_relations")["inputSchema"]
    assert set(schema["required"]) == {"profile", "session"}
    # M5c additive optional Hub routing only; no local read parameters were added.
    assert set(schema["properties"]) == {"profile", "session", "node_key"}


@pytest.mark.parametrize("name", USAGE_TOOLS + PROVIDER_TOOLS)
def test_usage_tools_are_profile_scoped_not_board_scoped(name: str) -> None:
    schema = _load(name)["inputSchema"]
    assert "board" not in schema["properties"]
    assert schema["additionalProperties"] is False
    assert "profile" in schema["properties"] and "profiles" in schema["properties"]


def test_usage_payload_keys_match_collector() -> None:
    assert set(_load("fleet_usage")["x-payload-keys"]) == {
        "period",
        "filters",
        "measurement",
        "totals",
        "coverage",
        "reconciliation",
        "errors",
        "groups",
        "pagination",
    }


def test_agents_payload_keys_match_collector() -> None:
    assert set(_load("fleet_agents")["x-payload-keys"]) == {
        "period",
        "filters",
        "agents",
        "pagination",
    }


def test_agents_params_are_the_closed_design_set() -> None:
    """§6.6.3 lists the agent parameters exhaustively; extension is a design change."""
    schema = _load("fleet_agents")["inputSchema"]
    # ``node_key`` is the M5c additive optional Hub-routing parameter, not a local filter.
    assert set(schema["properties"]) == {
        "node",
        "profile",
        "profiles",
        "since",
        "until",
        "state",
        "provider",
        "model",
        "source",
        "include_usage",
        "include_delegation_rows",
        "order",
        "limit",
        "cursor",
        "node_key",
    }
    assert schema["additionalProperties"] is False
    assert set(schema["properties"]["state"]["items"]["enum"]) == {
        "open",
        "ended",
        "reaped",
        "archived",
        "unknown",
    }


def test_usage_group_by_is_the_closed_design_set() -> None:
    props = _load("fleet_usage")["inputSchema"]["properties"]
    assert props["group_by"]["enum"] == [
        "profile",
        "host",
        "provider",
        "model",
        "day",
        "task",
        "billing_mode",
    ]
    assert props["task_scope"]["enum"] == ["main_loop", "auxiliary", "all"]


def test_providers_payload_keys_match_collector() -> None:
    assert set(_load("fleet_providers")["x-payload-keys"]) == {
        "filters",
        "providers",
        "pagination",
    }


def test_provider_limits_payload_keys_match_collector() -> None:
    assert set(_load("fleet_provider_limits")["x-payload-keys"]) == {
        "filters",
        "limits",
        "pagination",
    }


def test_providers_params_are_the_closed_design_set() -> None:
    """§6.6.4 lists the provider parameters exhaustively; extension is a design change."""
    schema = _load("fleet_providers")["inputSchema"]
    assert set(schema["properties"]) == {
        "node",
        "profile",
        "profiles",
        "include_routes",
        "provider",
        "limit",
        "cursor",
    }
    assert schema["additionalProperties"] is False
    assert schema["properties"]["limit"]["maximum"] == 500


def test_provider_limits_params_are_the_closed_design_set() -> None:
    """§6.6.7 lists five parameters; the limits tool takes no window and no order."""
    schema = _load("fleet_provider_limits")["inputSchema"]
    assert set(schema["properties"]) == {
        "node",
        "profile",
        "profiles",
        "provider",
        "limit",
        "cursor",
    }
    assert schema["additionalProperties"] is False
    assert schema["properties"]["limit"]["maximum"] == 500


def test_boards_takes_no_arguments() -> None:
    """``fleet_boards`` publishes the allowlist, so there is nothing for a caller to scope."""
    schema = _load("fleet_boards")["inputSchema"]
    # ``node_key`` is the M5c additive optional Hub-routing parameter, not a scope filter.
    assert set(schema["properties"]) == {"node_key"}
    assert schema["properties"]["node_key"]["type"] == ["string", "null"]
    assert "required" not in schema
    assert schema["additionalProperties"] is False


@pytest.mark.parametrize("name", NODE_KEY_TOOLS)
def test_node_key_schema_accepts_explicit_null(name: str) -> None:
    """Every Hub-routing tool publishes ``node_key`` as optional ``string|null``."""
    schema = _load(name)["inputSchema"]
    prop = schema["properties"]["node_key"]
    assert prop["type"] == ["string", "null"], name
    assert "node_key" not in schema.get("required", []), name
    assert schema["additionalProperties"] is False, name


def test_tasks_requires_board_and_caps_limit_at_500() -> None:
    """The 500-row hard cap matches ``read_board``; >500 is clamped, never an error."""
    schema = _load("fleet_tasks")["inputSchema"]
    assert schema["required"] == ["board"]
    assert schema["properties"]["limit"]["maximum"] == 500
    assert schema["properties"]["limit"]["minimum"] == 1
    assert schema["properties"]["offset"]["minimum"] == 0
    assert schema["additionalProperties"] is False


def test_tasks_declares_the_offset_paging_contract() -> None:
    keys = set(_load("fleet_tasks")["x-payload-keys"])
    for key in ("has_more", "next_offset", "truncated", "dropped", "limit_clamped", "tasks"):
        assert key in keys


def test_task_detail_params_are_board_and_task_id_only() -> None:
    """Detail reads one named task: no node/since/limit quartet and no paging."""
    schema = _load("fleet_task_detail")["inputSchema"]
    # ``node_key`` is the M5c additive optional Hub-routing parameter, not a local filter.
    assert set(schema["properties"]) == {"board", "task_id", "node_key"}
    assert schema["required"] == ["board", "task_id"]
    assert schema["additionalProperties"] is False


def test_task_detail_declares_the_excerpt_and_count_contract() -> None:
    keys = set(_load("fleet_task_detail")["x-payload-keys"])
    for key in (
        "task",
        "parents",
        "children",
        "links_limit",
        "parents_total",
        "children_total",
        "parents_truncated",
        "children_truncated",
        "parents_dropped",
        "children_dropped",
        "links_truncated",
        "comment_count",
        "event_count",
        "body_budget_chars",
        "tier",
    ):
        assert key in keys
    # Part 3 owns comment bodies and event payloads; this tool must not advertise them.
    assert "comments" not in keys
    assert "events" not in keys


def test_workers_params_are_the_kanban_scope_set() -> None:
    """Claims are scoped by board/profile; the 500-row cap matches ``read_workers``."""
    schema = _load("fleet_workers")["inputSchema"]
    # ``node_key`` is the M5c additive optional Hub-routing parameter, not a local filter.
    assert set(schema["properties"]) == {"board", "profile", "limit", "node_key"}
    assert schema["properties"]["limit"]["maximum"] == 500
    assert schema["properties"]["limit"]["minimum"] == 1
    assert schema["additionalProperties"] is False


def test_workers_declares_the_liveness_caveat() -> None:
    keys = set(_load("fleet_workers")["x-payload-keys"])
    for key in ("boards", "claims", "runs_total", "staleness", "liveness_caveat", "tier"):
        assert key in keys


def test_envelope_code_enum_is_the_closed_error_vocabulary() -> None:
    """The published enum must list every emitted code — a stale enum rejects real envelopes."""
    from hermes_fleetwatch.core import ERROR_CODES

    doc = json.loads((SCHEMA_DIR / "core" / "envelope.schema.json").read_text(encoding="utf-8"))
    enum = doc["properties"]["code"]["enum"]
    assert None in enum
    assert sorted(code for code in enum if code is not None) == sorted(ERROR_CODES)
    # Additive vocabulary growth is not a breaking change: the version stays put.
    assert doc["properties"]["schema_version"]["const"] == 1


def test_boards_row_schema_keeps_unread_counts_nullable() -> None:
    """missing != empty: counts are ``integer|null`` / ``object|null``, never implicitly 0."""
    row = _load("fleet_boards")["x-row-schema"]
    for field, kind in (
        ("task_count", "integer"),
        ("counts_by_status", "object"),
        ("last_activity_at", "integer"),
        ("tier", "string"),
    ):
        assert row["properties"][field]["type"] == [kind, "null"]
    assert row["properties"]["duplicate_homes"]["type"] == "boolean"
    assert set(row["required"]) == {
        "host",
        "home",
        "profile",
        "board",
        "workspace",
        "db_present",
        "state",
        "code",
        "reason",
        "counts_by_status",
        "task_count",
        "last_activity_at",
        "duplicate_homes",
        "tier",
    }


def test_removed_hidden_count_fields_appear_nowhere_under_schema() -> None:
    """QA-001: the removed hidden-count fields must not reappear in any schema doc.

    ``profile_activity_hidden`` / ``profile_activity_note`` were deleted from
    ``fleet_status.json`` because a count of withheld profiles is itself an oracle.  This
    pins that down across *every* published descriptor so a description rewrite or a
    stale ``x-payload-keys`` entry cannot silently revive the field.
    """
    banned = ("profile_activity_hidden", "profile_activity_note")
    offenders = [
        f"{path.relative_to(SCHEMA_DIR)}: {name}"
        for path in sorted(SCHEMA_DIR.rglob("*.json"))
        for name in banned
        if name in path.read_text(encoding="utf-8")
    ]
    assert not offenders, offenders
