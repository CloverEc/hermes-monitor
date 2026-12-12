"""QA-001 / QA-012 regression: profile scope is enforced before any read.

The leak this module pins down: ``core/logs.py`` and ``core/profiles.py`` were home-wide
collectors with no reference to ``sessions.allow_profiles``, so a profile the operator never
allowlisted still surfaced — by name, by log line, by goal, by cron job, by gateway lock, by
usage totals — through ``fleet_snapshot`` and friends (captured as a raw
``QA001-SENTINEL-LEAK-NXLOG`` line inside the ``fleet_snapshot`` response).

The contract under test is *ingestion-time* gating, not output masking: a denied profile is
never opened, enumerated, aggregated or named, so its existence is indistinguishable from a
profile that never existed. Everything here runs against the synthetic home built by
``tests.qa_scope_fixtures`` — never a real ``~/.hermes``.

Deliberate non-goal: **prose is not scanned.** If an allowlisted board's task body or comment
text literally spells a hidden profile's name, that text is board content, not a profile
reference, and is returned unchanged. Whether free text should be scrubbed is an owner
decision still pending; it is out of scope for this module and for PR-Q1.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
from mcp import ClientSession
from mcp.client import streamable_http as streamable_http_mod
from mcp.client.stdio import StdioServerParameters, stdio_client

from hermes_fleetwatch.core.config import Config
from hermes_fleetwatch.mcp_server import server as server_mod
from tests.qa_scope_fixtures import (
    ALPHA,
    BETA,
    DEAD,
    LIVE,
    MISSING,
    NX,
    TOMB,
    VISIBLE,
    all_sentinels,
    build_qa_home,
    qa_config,
    qa_mapping,
    write_qa_config,
)
from tests.test_mcp_server import _call

#: Response budget the MCP surface honours (DESIGN §6.4).
BUDGET_BYTES = 65_536

WORKTREE = Path(__file__).resolve().parents[1]

#: One valid call per published tool, all scoped to allowlisted targets only.
TOOL_CALLS: dict[str, dict[str, Any]] = {
    "fleet_snapshot": {},
    "fleet_findings": {},
    "fleet_status": {},
    "fleet_sessions": {"profile": LIVE},
    "fleet_session_messages": {"profile": LIVE, "session": "qaS1"},
    "fleet_session_search": {"profile": LIVE, "query": "QA001"},
    "fleet_session_relations": {"profile": LIVE, "session": "qaS1"},
    "fleet_usage": {},
    "fleet_agents": {},
    "fleet_providers": {},
    "fleet_provider_limits": {},
    "fleet_boards": {},
    "fleet_tasks": {"board": ALPHA},
    "fleet_task_detail": {"board": ALPHA, "task_id": "qaT1"},
    "fleet_task_comments": {"board": ALPHA, "task_id": "qaT1", "include_body": True},
    "fleet_task_events": {"board": ALPHA, "task_id": "qaT1"},
    "fleet_workers": {"board": ALPHA},
}

#: Substrings that must never appear in a response while the allowlist hides them.
FORBIDDEN_TOKENS: tuple[str, ...] = (
    NX,
    TOMB,
    MISSING,
    BETA,
    "qaN1",  # the hidden profile's session id
    "qaB1",  # the forbidden board's task id
    *all_sentinels(),
)


@pytest.fixture()
def qa_home(tmp_path: Path) -> Path:
    return build_qa_home(tmp_path)


@pytest.fixture()
def qa_cfg(qa_home: Path) -> Config:
    return qa_config(qa_home)


def _doc_size(payload: Any) -> int:
    """The byte guard the tools actually apply: compact JSON of the document."""
    return len(json.dumps(payload, separators=(",", ":"), default=str).encode("utf-8"))


def _assert_quiet(text: str, *, where: str) -> None:
    for token in FORBIDDEN_TOKENS:
        assert token not in text, f"{where}: hidden profile surfaced {token!r}"


def _walk_paths(value: Any, path: str = "$") -> list[tuple[str, str]]:
    """Every string under a key that names a file location, with its JSON path."""
    out: list[tuple[str, str]] = []
    locators = {"source", "path", "evidence", "home", "db", "database", "file", "dir"}
    if isinstance(value, dict):
        for key, item in value.items():
            here = f"{path}/{key}"
            if key in locators and isinstance(item, str):
                out.append((here, item))
            out.extend(_walk_paths(item, here))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            out.extend(_walk_paths(item, f"{path}[{index}]"))
    return out


# --- (a) cross-tool sentinel scan: in-process, HTTP, and stdio -------------------------


def test_every_tool_hides_the_denied_profile_in_process(qa_cfg: Config, tmp_path: Path) -> None:
    """All 17 tools, the in-memory transport: no name, id, sentinel or board id escapes."""
    assert set(TOOL_CALLS) == {
        "fleet_snapshot",
        "fleet_findings",
        "fleet_status",
        "fleet_sessions",
        "fleet_session_messages",
        "fleet_session_search",
        "fleet_session_relations",
        "fleet_usage",
        "fleet_agents",
        "fleet_providers",
        "fleet_provider_limits",
        "fleet_boards",
        "fleet_tasks",
        "fleet_task_detail",
        "fleet_task_comments",
        "fleet_task_events",
        "fleet_workers",
    }
    for name, arguments in TOOL_CALLS.items():
        is_error, _payload, text = _call(qa_cfg, name, arguments, tmp_path)
        assert is_error is False, name
        _assert_quiet(text, where=name)
        # (i) budget invariant survives gating
        assert _doc_size(_payload) <= BUDGET_BYTES, name


def test_every_tool_hides_the_denied_profile_over_http(qa_cfg: Config) -> None:
    """Same 17 tools through the StreamableHTTP app — the transport must not change the answer."""
    server = server_mod.build_server(qa_cfg, host="127.0.0.1", port=8765)
    app = server.streamable_http_app()
    open_stream = streamable_http_mod.streamablehttp_client

    def factory(*_args: Any, **_kwargs: Any) -> Any:
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8765"
        )

    async def go() -> dict[str, str]:
        seen: dict[str, str] = {}
        async with server.session_manager.run():
            async with open_stream("http://127.0.0.1:8765/mcp", httpx_client_factory=factory) as (
                read,
                write,
                _,
            ):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    for name, arguments in TOOL_CALLS.items():
                        result = await session.call_tool(name, arguments)
                        assert result.isError is False, name
                        seen[name] = "".join(
                            getattr(item, "text", "") or "" for item in result.content
                        )
        return seen

    for name, text in asyncio.run(go()).items():
        _assert_quiet(text, where=f"http:{name}")
        assert _doc_size(json.loads(text)) <= BUDGET_BYTES, name


def test_every_tool_hides_the_denied_profile_over_stdio(qa_home: Path, tmp_path: Path) -> None:
    """The stdio subprocess entry point, driven as a real MCP client would drive it."""
    config_path = write_qa_config(tmp_path / "qa.json", qa_mapping(qa_home))
    env = {
        **os.environ,
        "PYTHONPATH": str(WORKTREE / "src"),
        "HERMES_FLEETWATCH_CONFIG": str(config_path),
    }
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "hermes_fleetwatch.mcp_server", "--config", str(config_path)],
        env=env,
    )

    async def go() -> dict[str, str]:
        seen: dict[str, str] = {}
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                listed = await session.list_tools()
                assert [tool.name for tool in listed.tools] == list(TOOL_CALLS)
                for name, arguments in TOOL_CALLS.items():
                    result = await session.call_tool(name, arguments)
                    assert result.isError is False, name
                    seen[name] = "".join(getattr(item, "text", "") or "" for item in result.content)
        return seen

    for name, text in asyncio.run(go()).items():
        _assert_quiet(text, where=f"stdio:{name}")
        assert _doc_size(json.loads(text)) <= BUDGET_BYTES, name


# --- (b) forbidden and absent share one rejection envelope ---------------------------


def test_denied_and_absent_profiles_share_one_envelope(qa_cfg: Config, tmp_path: Path) -> None:
    """QA-001: ``qa-profile-nx`` exists on disk, ``qa-profile-missing`` never did.

    The two must be byte-identical, because a differing code or reason would itself answer
    "does this profile exist?" — the exact oracle the allowlist exists to remove.
    """
    for name, arguments in (
        ("fleet_sessions", {"profile": NX}),
        ("fleet_session_messages", {"profile": NX, "session": "qaS1"}),
        ("fleet_session_search", {"profile": NX, "query": "QA001"}),
        ("fleet_session_relations", {"profile": NX, "session": "qaS1"}),
        ("fleet_usage", {"profile": NX}),
    ):
        absent_args = dict(arguments)
        absent_args["profile"] = MISSING
        _, denied, denied_text = _call(qa_cfg, name, arguments, tmp_path)
        _, absent, absent_text = _call(qa_cfg, name, absent_args, tmp_path)
        # ``read_at``/``staleness_s`` are the clock, not the answer.
        clockless = ("read_at", "staleness_s")
        assert {k: v for k, v in denied.items() if k not in clockless} == {
            k: v for k, v in absent.items() if k not in clockless
        }, name
        assert denied["code"] == "E_NOT_FOUND", name
        assert denied["state"] == "unreachable", name
        _assert_quiet(denied_text, where=f"deny:{name}")
        assert str(qa_cfg.homes[0]) not in json.dumps(denied), name
        stripped = [json.loads(absent_text), json.loads(denied_text)]
        for doc in stripped:
            for key in clockless:
                doc.pop(key, None)
        assert stripped[0] == stripped[1], name


def test_profile_deny_is_not_found_while_board_deny_keeps_its_code(
    qa_cfg: Config, tmp_path: Path
) -> None:
    """The unified code is scoped to profiles: board policy still answers ``E_FORBIDDEN``.

    A profile deny must be indistinguishable from a missing profile, so it is ``E_NOT_FOUND``.
    A board outside ``boards.include`` is a configuration refusal, not an absence, and keeps
    its own code — which is why the two must not be conflated in callers' error handling.
    """
    _, profile_payload, profile_text = _call(qa_cfg, "fleet_sessions", {"profile": NX}, tmp_path)
    assert profile_payload["code"] == "E_NOT_FOUND"
    assert "E_FORBIDDEN" not in profile_text

    _, board_payload, _ = _call(qa_cfg, "fleet_tasks", {"board": BETA}, tmp_path)
    assert board_payload["code"] == "E_FORBIDDEN"


# --- (c) an empty allowlist denies everything ----------------------------------------


def test_empty_allowlist_denies_every_tool(qa_home: Path, tmp_path: Path) -> None:
    """No ``sessions.allow_profiles`` names ⇒ no profile is readable, not even the live one."""
    cfg = qa_config(qa_home, allow=())
    for name, arguments in TOOL_CALLS.items():
        is_error, _payload, text = _call(cfg, name, arguments, tmp_path)
        assert is_error is False, name
        # Boards are governed by ``boards.include``, a separate scope: board content may
        # still appear. What must vanish is every profile-scoped token, including the
        # allowlisted profile's own name — an empty allowlist permits nobody.
        for token in (LIVE, DEAD, NX, TOMB, MISSING):
            assert token not in text, f"{name}: {token!r} leaked under an empty allowlist"

    _, snapshot, _ = _call(cfg, "fleet_snapshot", {}, tmp_path)
    node = snapshot["value"]["homes"][0]
    assert node["profiles"]["profiles"]["value"]["profiles"] == []
    assert snapshot["value"]["config_echo"]["sessions"]["allow_profiles"] == []


# --- (d) two homes, one profile name -------------------------------------------------


def test_same_profile_name_in_two_homes_stays_per_home(tmp_path: Path) -> None:
    """A shared profile name must not merge homes or leak the other home's content.

    The session tools deliberately refuse a multi-home config ("read exactly one
    HERMES_HOME"), so isolation is asserted on the tools that do span homes: the snapshot
    must report one node per home, each with the same allowed profile and its own path. The
    usage tool's honest multi-home refusal must also stay silent: it may say it reads one
    home, never which profiles it found.
    """
    first = build_qa_home(tmp_path / "a", marker="-A")
    second = build_qa_home(tmp_path / "b", marker="-B")
    cfg = qa_config(first, allow=(LIVE,), extra_homes=(second,))

    _, payload, text = _call(cfg, "fleet_snapshot", {}, tmp_path)
    homes = payload["value"]["homes"]
    assert len(homes) == 2
    assert len({node["home"] for node in homes}) == 2
    for node in homes:
        names = [row["name"] for row in node["profiles"]["profiles"]["value"]["profiles"]]
        assert names == [LIVE]
    _assert_quiet(text, where="multi-home:snapshot")

    _, status, status_text = _call(cfg, "fleet_status", {}, tmp_path)
    nodes = status["value"]["nodes"]
    assert [node["profiles"] for node in nodes] == [[LIVE], [LIVE]]
    _assert_quiet(status_text, where="multi-home:status")

    _, usage, usage_text = _call(cfg, "fleet_usage", {}, tmp_path)
    assert usage["state"] == "unknown"
    assert "777000" not in usage_text
    _assert_quiet(usage_text, where="multi-home:usage")


# --- (e) aggregates are computed over the allowlist only -----------------------------


def test_usage_totals_exclude_the_denied_profile(qa_cfg: Config, tmp_path: Path) -> None:
    """The hidden profile billed 777k tokens; the published total must not move for it."""
    _, payload, text = _call(qa_cfg, "fleet_usage", {}, tmp_path)
    value = payload["value"]
    assert value["filters"]["profiles"] == [DEAD, LIVE]
    assert value["totals"]["tokens_in"] == 1_000
    assert value["totals"]["tokens_out"] == 1_000
    assert "777000" not in text
    _assert_quiet(text, where="usage")


def test_status_counts_only_allowlisted_profiles(qa_cfg: Config, tmp_path: Path) -> None:
    _, payload, text = _call(qa_cfg, "fleet_status", {}, tmp_path)
    node = payload["value"]["nodes"][0]
    assert node["profiles"] == [DEAD, LIVE]
    assert node["boards"] == [ALPHA]
    _assert_quiet(text, where="status")


# --- (f) board identity columns collapse, allowlisted ones do not --------------------


def test_board_identity_fields_collapse_to_null_with_positive_controls(
    qa_cfg: Config, tmp_path: Path
) -> None:
    """A hidden assignee/author/actor reads exactly like "unassigned" — and allowed ones stay."""
    _, tasks, _ = _call(qa_cfg, "fleet_tasks", {"board": ALPHA}, tmp_path)
    by_id = {row["id"]: row for row in tasks["value"]["tasks"]}
    assert by_id["qaT1"]["assignee"] is None  # names the hidden profile
    assert by_id["qaT3"]["assignee"] is None  # genuinely never assigned — same shape
    assert by_id["qaT2"]["assignee"] == LIVE  # positive control

    _, comments, _ = _call(
        qa_cfg,
        "fleet_task_comments",
        {"board": ALPHA, "task_id": "qaT1", "include_body": True},
        tmp_path,
    )
    assert [row["author"] for row in comments["value"]["comments"]] == [None]
    _, allowed_comments, _ = _call(
        qa_cfg,
        "fleet_task_comments",
        {"board": ALPHA, "task_id": "qaT2", "include_body": True},
        tmp_path,
    )
    assert allowed_comments["value"]["comments"][0]["author"] == LIVE
    assert VISIBLE["comment"] in json.dumps(allowed_comments["value"])

    _, events, _ = _call(qa_cfg, "fleet_task_events", {"board": ALPHA, "task_id": "qaT1"}, tmp_path)
    assert [row["payload"]["actor"] for row in events["value"]["events"]] == [None]
    _, allowed_events, _ = _call(
        qa_cfg, "fleet_task_events", {"board": ALPHA, "task_id": "qaT2"}, tmp_path
    )
    assert allowed_events["value"]["events"][0]["payload"]["actor"] == LIVE

    # the forbidden board is not addressable at all
    # A board outside ``boards.include`` and a board that never existed answer alike: the
    # only difference is the caller's own name echoed back in the reason.
    _, beta_tasks, _ = _call(qa_cfg, "fleet_tasks", {"board": BETA}, tmp_path)
    _, ghost_tasks, _ = _call(qa_cfg, "fleet_tasks", {"board": "qa-gamma"}, tmp_path)
    assert beta_tasks["code"] == ghost_tasks["code"] == "E_FORBIDDEN"
    assert beta_tasks["state"] == ghost_tasks["state"]
    assert beta_tasks["reason"].replace(BETA, "<board>") == ghost_tasks["reason"].replace(
        "qa-gamma", "<board>"
    )


def test_snapshot_board_run_trigger_is_collapsed(qa_cfg: Config, tmp_path: Path) -> None:
    """The board run row's ``profile`` is a run trigger: it collapses like an assignee."""
    _, payload, text = _call(qa_cfg, "fleet_snapshot", {}, tmp_path)
    board = payload["value"]["homes"][0]["boards"][ALPHA]
    runs = {row["task_id"]: row for row in board["runs"]["value"]["rows"]}
    assert runs["qaT1"]["profile"] is None
    assert runs["qaT2"]["profile"] == LIVE
    _assert_quiet(text, where="snapshot:runs")


# --- (g) the allowlist is auditable from the response itself -------------------------


def test_config_echo_publishes_the_allowlist_and_nothing_else(
    qa_cfg: Config, tmp_path: Path
) -> None:
    _, payload, _ = _call(qa_cfg, "fleet_snapshot", {}, tmp_path)
    echo = payload["value"]["config_echo"]
    assert echo["sessions"]["allow_profiles"] == sorted([LIVE, DEAD])
    assert set(echo["sessions"]) == {"allow_profiles"}


# --- (h) no evidence path points at a hidden profile ---------------------------------


def test_no_response_locator_mentions_a_hidden_profile(qa_cfg: Config, tmp_path: Path) -> None:
    """A ``profiles/<name>/…`` path is an existence proof even when the row is gone."""
    for name, arguments in TOOL_CALLS.items():
        _, payload, text = _call(qa_cfg, name, arguments, tmp_path)
        for where, value in _walk_paths(payload):
            for token in (NX, TOMB, MISSING):
                assert f"profiles/{token}" not in value, f"{name}{where} -> {value}"
        assert f"profiles/{NX}" not in text, name


# --- (i) redaction still applies to allowlisted content ------------------------------


def test_redaction_and_budget_survive_the_gate(qa_cfg: Config, tmp_path: Path) -> None:
    """Gating must not bypass the redactor: a PEM block in an allowed message is masked."""
    _, payload, text = _call(
        qa_cfg, "fleet_session_messages", {"profile": LIVE, "session": "qaS1"}, tmp_path
    )
    assert VISIBLE["message"] in json.dumps(payload["value"])
    assert "MIIQA001FAKEKEYBODY" not in text
    assert "[REDACTED:PEM]" in text
    assert _doc_size(payload) <= BUDGET_BYTES
