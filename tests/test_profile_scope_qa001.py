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
from hermes_fleetwatch.core.profile_scope import ProfileGate
from hermes_fleetwatch.mcp_server import server as server_mod
from tests.qa_scope_fixtures import (
    ALPHA,
    BETA,
    DEAD,
    LIVE,
    MISSING,
    NX,
    ROOT_MARKERS,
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
    "fleet_workers": {"board": ALPHA, "profile": NX},
    "fleet_info": {},
}

#: Substrings that must never appear in a response while the allowlist hides them.
FORBIDDEN_TOKENS: tuple[str, ...] = (
    NX,
    TOMB,
    MISSING,
    BETA,
    "qaN1",  # the hidden profile's session id
    "qaB1",  # the forbidden board's task id
    # host-level rows belong to the default profile, which the fixture never allowlists
    *ROOT_MARKERS,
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
    """All 18 tools, the in-memory transport: no name, id, sentinel or board id escapes."""
    assert set(TOOL_CALLS) == {
        "fleet_snapshot",
        "fleet_findings",
        "fleet_status",
        "fleet_info",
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
    """Same 18 tools through the StreamableHTTP app — the transport must not change the answer."""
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


# --- (b2) every profile-ish *filter* answers denied like absent -----------------------

#: One probe per (tool, argument, base arguments) that carries a profile-ish filter.
#: Every registration in ``mcp_server/server.py`` that accepts ``profile``, ``profiles``
#: or ``assignee`` is listed; a new such argument must be added here.
PROFILE_FILTER_PROBES: tuple[tuple[str, str, dict[str, Any]], ...] = (
    ("fleet_sessions", "profile", {}),
    ("fleet_session_messages", "profile", {"session": "qaS1"}),
    ("fleet_session_search", "profile", {"query": "QA001"}),
    ("fleet_session_relations", "profile", {"session": "qaS1"}),
    ("fleet_usage", "profile", {}),
    ("fleet_usage", "profiles", {}),
    ("fleet_agents", "profile", {}),
    ("fleet_agents", "profiles", {}),
    ("fleet_workers", "profile", {"board": ALPHA}),
    ("fleet_tasks", "assignee", {"board": ALPHA}),
)

#: Probe arguments whose value is a list of names rather than a single name.
LIST_ARGUMENTS: frozenset[str] = frozenset({"profiles"})

#: Fields that report when the read happened, not what it found.  Any key ending in
#: ``_at`` or ``_age_s`` is treated the same way: two calls a second apart may disagree
#: on how old the same unreadable row is.
CLOCK_FIELDS: tuple[str, ...] = ("read_at", "staleness_s")


def _is_clock(key: str) -> bool:
    return key in CLOCK_FIELDS or key.endswith(("_at", "_age_s", "age_s"))


def _spell(base: dict[str, Any], argument: str, literal: str) -> dict[str, Any]:
    spelled = dict(base)
    spelled[argument] = [literal] if argument in LIST_ARGUMENTS else literal
    return spelled


def _answer(payload: dict[str, Any], literal: str) -> dict[str, Any]:
    """The answer with the clock dropped and the caller's own literal neutralised.

    A caller-chosen string echoed back (``filters.assignee``, a board name in a reason)
    carries no information the caller did not already have, so both sides are compared
    with that string replaced by a placeholder.
    """
    doc = json.loads(json.dumps(payload, default=str).replace(literal, "<profile>"))

    def strip(node: Any) -> Any:
        if isinstance(node, dict):
            return {key: strip(value) for key, value in node.items() if not _is_clock(key)}
        if isinstance(node, list):
            return [strip(item) for item in node]
        return node

    return strip(doc)


def test_every_profile_filter_answers_denied_like_never_existing(
    qa_cfg: Config, tmp_path: Path
) -> None:
    """F1: ``profile=NX`` and ``profile=<never existed>`` must return the same answer.

    Any difference — a different ``state``, a null filter echo on one side only, a reason
    that names the filter — tells the caller whether the hidden profile exists.  The sweep
    covers every tool that takes a profile-ish argument, not just the ones audited above.
    """
    assert {tool for tool, _, _ in PROFILE_FILTER_PROBES} <= set(TOOL_CALLS)
    for tool, argument, base in PROFILE_FILTER_PROBES:
        where = f"{tool}.{argument}"
        _, denied, denied_text = _call(qa_cfg, tool, _spell(base, argument, NX), tmp_path)
        _, absent, absent_text = _call(qa_cfg, tool, _spell(base, argument, MISSING), tmp_path)
        denied_answer = _answer(denied, NX)
        absent_answer = _answer(absent, MISSING)
        assert denied_answer == absent_answer, where
        assert _answer(json.loads(denied_text), NX) == _answer(json.loads(absent_text), MISSING), (
            where
        )
        # nothing hidden may ride along in the denied answer, and no path may point at it
        _assert_quiet(json.dumps(denied_answer), where=where)
        for where_path, value in _walk_paths(denied_answer):
            assert f"profiles/{NX}" not in value, f"{where}{where_path}"


def test_workers_profile_filter_denies_without_echoing_the_name(
    qa_cfg: Config, tmp_path: Path
) -> None:
    """F1: the filter is dropped *and* its echo is dropped; allowed names still select."""
    allowed_args = {"board": ALPHA, "profile": LIVE}
    _, allowed, _ = _call(qa_cfg, "fleet_workers", allowed_args, tmp_path)
    assert [row["profile"] for row in allowed["value"]["claims"]] == [LIVE]
    assert allowed["value"]["boards"][0]["profile_filter"] == LIVE

    _, denied, denied_text = _call(
        qa_cfg, "fleet_workers", {"board": ALPHA, "profile": NX}, tmp_path
    )
    assert denied["state"] == "empty"
    assert denied["value"]["claims"] == []
    assert denied["value"]["count"] == 0
    assert denied["value"]["filters"]["profile"] is None
    assert denied["value"]["boards"][0]["profile_filter"] is None
    assert "matching profile" not in denied["reason"]
    assert NX not in denied_text

    # Kanban matches ``lower(trim(profile))``, so an alternate spelling is the same name
    # and must not revive the echo.
    _, cased, cased_text = _call(
        qa_cfg, "fleet_workers", {"board": ALPHA, "profile": NX.upper()}, tmp_path
    )
    assert _answer(cased, NX.upper()) == _answer(denied, NX)
    assert NX.upper() not in cased_text


def test_hidden_collapsed_identity_matches_a_genuinely_unowned_row(
    qa_cfg: Config, tmp_path: Path
) -> None:
    """F3: ``is None`` is not enough — a hidden assignee must look exactly unassigned."""
    _, tasks, _ = _call(qa_cfg, "fleet_tasks", {"board": ALPHA}, tmp_path)
    by_id = {row["id"]: row for row in tasks["value"]["tasks"]}
    hidden, unowned = by_id["qaT1"], by_id["qaT3"]
    assert set(hidden) == set(unowned)
    identity = ("assignee", "actor", "author", "profile", "owner", "reviewer")
    assert {key: hidden[key] for key in set(hidden) & set(identity)} == {
        key: unowned[key] for key in set(unowned) & set(identity)
    }
    assert set(hidden) - set(unowned) == set()
    assert hidden["assignee"] is None and unowned["assignee"] is None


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

    # F2: the host-level ``state.db`` and ``cron/`` rows are the default profile's data.
    # With no allowlist they must be *absent*, not merely unnamed: an empty row list, and
    # no per-profile bookkeeping left behind about the store that was skipped.
    goals = node["goals"]
    assert goals["state"] == "empty"
    assert goals["value"]["rows"] == []
    assert goals["value"]["count"] == 0
    assert goals["value"]["files"] == []
    cron = node["cron"]
    assert cron["state"] == "empty"
    assert cron["value"]["cron"] == []
    assert cron["value"]["count"] == 0
    assert cron["value"]["profiles_scanned"] == 0
    assert cron["value"]["absent"] == []
    assert "in scope" in goals["reason"] and "default-profile" in goals["reason"]
    assert "in scope" in cron["reason"] and "default-profile" in cron["reason"]

    # the same rows *do* appear once ``default`` is named — the absence above is the gate,
    # not an empty fixture
    listed = qa_config(qa_home, allow=(LIVE, DEAD, "default"))
    _, with_default, with_default_text = _call(listed, "fleet_snapshot", {}, tmp_path)
    default_node = with_default["value"]["homes"][0]
    assert [row["key"] for row in default_node["goals"]["value"]["rows"]]
    assert default_node["cron"]["value"]["cron"]
    for marker in ROOT_MARKERS:
        assert marker in with_default_text, marker
    # naming ``default`` admits the host rows only: the hidden profiles stay hidden
    for token in (NX, TOMB, MISSING, *all_sentinels()):
        assert token not in with_default_text, token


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


def test_names_profile_collapses_hidden_names_case_insensitively() -> None:
    """Hidden ``ops`` is caught in any case; allowed ``ops-backup`` survives (N1/F4)."""
    gate = ProfileGate(frozenset({"ops-backup"}))
    denied = ("ops",)
    for value in ("ops", "OPS", "Profile=OPS", "profiles/ops/state.db"):
        assert gate.names_profile(value, denied) is True, value
    for value in ("ops-backup", "OPS-BACKUP", "Profile=OPS-BACKUP", "xops", "ops-backup2"):
        assert gate.names_profile(value, denied) is False, value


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
