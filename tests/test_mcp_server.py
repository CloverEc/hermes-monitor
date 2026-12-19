"""MCP server surface (DESIGN §6.2, §6.3): tools, envelopes, redaction, transports, auth.

These tests need the optional ``mcp`` extra, so CI runs them in the dedicated MCP job
(``uv sync --extra dev --extra mcp``) and the base matrix ignores this file — the base
install must keep working with no SDK present (see
``tests/test_smoke.py::test_mcp_console_script_fails_actionably_without_the_extra``).

Transport is the SDK's in-memory client/server pair
(``mcp.shared.memory.create_connected_server_and_client_session``): a real MCP handshake and
real ``call_tool`` round-trip over memory streams, no sockets, no subprocess. The FM-44
continuation parity test additionally spawns one real stdio subprocess and compares it with
memory and StreamableHTTP, because two in-process transports cannot catch a stdio-only
serialization difference.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import time
import types
from pathlib import Path
from typing import Any

import httpx
import pytest
from mcp import ClientSession
from mcp.client import streamable_http as streamable_http_mod
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.shared.memory import create_connected_server_and_client_session

from hermes_fleetwatch import core as core_mod
from hermes_fleetwatch.core.config import Config
from hermes_fleetwatch.mcp_server import server as server_mod
from hermes_fleetwatch.mcp_server.auth import (
    BearerAuthMiddleware,
    HttpAuthError,
    is_loopback,
    resolve_http_auth,
)
from hermes_fleetwatch.mcp_server.tools import TOOL_NAMES
from tests.test_schemas import NODE_KEY_TOOLS
from tests.test_sessions import BASE, Home

SCHEMA_DIR = Path(server_mod.__file__).resolve().parents[1] / "schema"
ALPHA_SECRET = "sk-proj-AbCdEf0123456789UvWx"
GITHUB_SECRET = "ghp_abcdefghijklmnopqrstuvwxyz0123456789"


# --- fixtures -----------------------------------------------------------------------


@pytest.fixture()
def home(tmp_path: Path) -> Home:
    holder = Home(tmp_path / "home")
    con = holder.build()
    holder.add_session(con, "s1", started=BASE, last=BASE + 10, title="alpha session")
    holder.add_session(con, "s2", started=BASE + 20, last=BASE + 30, parent="s1")
    holder.add_session(con, "s3", started=BASE + 40, last=BASE + 50)
    holder.add_message(con, "s1", "user", "hello alpha", ts=BASE)
    holder.add_message(con, "s1", "assistant", f"key {ALPHA_SECRET} leaked", ts=BASE + 1)
    holder.add_message(
        con,
        "s1",
        "tool",
        f"TOOL BODY {GITHUB_SECRET} password=hunter2",
        ts=BASE + 2,
        tool_name="terminal",
    )
    return holder


@pytest.fixture()
def cfg(home: Home) -> Config:
    return Config.from_mapping(
        {"homes": [str(home.root)], "sessions": {"allow_profiles": ["alpha"]}}
    )


def _run(server: Any, name: str, arguments: dict[str, Any]) -> tuple[bool, dict[str, Any], str]:
    """One MCP call over the in-memory transport; returns (isError, envelope, raw text)."""

    async def go() -> tuple[bool, dict[str, Any], str]:
        async with create_connected_server_and_client_session(server._mcp_server) as session:
            result = await session.call_tool(name, arguments)
            text = "".join(getattr(item, "text", "") or "" for item in result.content)
            try:
                payload = json.loads(text) if text else {}
            except json.JSONDecodeError:  # an isError result carries free text, not an envelope
                payload = {}
            if result.structuredContent is not None:
                assert result.structuredContent == payload
            return bool(result.isError), payload, text

    return asyncio.run(go())


def _call(cfg: Config, name: str, arguments: dict[str, Any], tmp_path: Path) -> Any:
    server = server_mod.build_server(cfg, tmp_root=tmp_path / "scratch")
    return _run(server, name, arguments)


def _list_tools(cfg: Config) -> list[Any]:
    server = server_mod.build_server(cfg)

    async def go() -> list[Any]:
        async with create_connected_server_and_client_session(server._mcp_server) as session:
            listed = await session.list_tools()
            return list(listed.tools)

    return asyncio.run(go())


# --- tool list and schema sync ------------------------------------------------------


def test_advertises_exactly_the_published_tools(cfg: Config) -> None:
    assert len(TOOL_NAMES) == 18
    assert [tool.name for tool in _list_tools(cfg)] == list(TOOL_NAMES)


def test_every_tool_advertises_read_only_hints(cfg: Config) -> None:
    """The wire form, not the constant: a client must see ``readOnlyHint: true`` (m3f-M6).

    ChatGPT treats a tool *without* the hint as a write action and asks for confirmation
    ("Tools without this hint are treated as write actions"), which is why docs/chatgpt-connect.md
    tells readers the fifteen tools are not treated as writes. The annotations were set at
    construction and never asserted to survive the handshake — this closes that gap for every
    tool, and pins ``openWorldHint: false`` so no tool claims to reach the open world.
    """
    tools = _list_tools(cfg)
    assert len(tools) == len(TOOL_NAMES)
    for tool in tools:
        annotations = tool.annotations
        assert annotations is not None, tool.name
        assert annotations.readOnlyHint is True, tool.name
        assert annotations.openWorldHint is False, tool.name
        assert annotations.destructiveHint is not True, tool.name


def test_every_tool_has_a_published_schema_file() -> None:
    published = {path.stem for path in SCHEMA_DIR.glob("*.json")}
    assert set(TOOL_NAMES) <= published
    for name in TOOL_NAMES:
        assert (SCHEMA_DIR / f"{name}.json").is_file(), name


def test_advertised_descriptors_equal_the_published_schemas(cfg: Config) -> None:
    """Deep equality, not a subset: the descriptor a client sees IS the schema file (M3b-M2).

    Name, description and the whole ``inputSchema`` — per-parameter descriptions, bounds,
    enums, ``additionalProperties: false`` — are compared byte-for-byte after a JSON round
    trip. A lossy projection used to pass the old subset test; now it cannot.
    """
    for tool in _list_tools(cfg):
        published = json.loads((SCHEMA_DIR / f"{tool.name}.json").read_text(encoding="utf-8"))
        assert tool.name == published["name"]
        assert tool.description == published["description"], tool.name
        assert tool.inputSchema == published["inputSchema"], tool.name


def test_the_server_reports_no_schema_drift(cfg: Config) -> None:
    server = server_mod.build_server(cfg)
    assert server_mod.descriptor_drift(server) == []
    assert server_mod.signature_drift(server) == []


def test_drift_check_catches_a_mutated_schema(cfg: Config, tmp_path: Path) -> None:
    """Drop a description, a bound and a property in a copy of the schemas; all must be caught."""
    mutated = tmp_path / "schema"
    mutated.mkdir()
    for path in SCHEMA_DIR.glob("*.json"):
        (mutated / path.name).write_text(path.read_text(encoding="utf-8"), encoding="utf-8")

    target = mutated / "fleet_sessions.json"
    document = json.loads(target.read_text(encoding="utf-8"))
    del document["inputSchema"]["properties"]["limit"]["description"]
    document["inputSchema"]["properties"]["limit"].pop("maximum")
    document["inputSchema"]["properties"].pop("include_archived")
    target.write_text(json.dumps(document), encoding="utf-8")

    server = server_mod.build_server(cfg)
    assert server_mod.descriptor_drift(server, schema_dir=mutated) == [
        "fleet_sessions: inputSchema differs from fleet_sessions.json"
    ]
    problems = server_mod.signature_drift(server, schema_dir=mutated)
    assert any("include_archived" in problem for problem in problems), problems


def test_drift_check_catches_a_mutated_description(cfg: Config, tmp_path: Path) -> None:
    mutated = tmp_path / "schema"
    mutated.mkdir()
    for path in SCHEMA_DIR.glob("*.json"):
        (mutated / path.name).write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
    target = mutated / "fleet_status.json"
    document = json.loads(target.read_text(encoding="utf-8"))
    document["description"] = "something else"
    target.write_text(json.dumps(document), encoding="utf-8")

    server = server_mod.build_server(cfg)
    assert server_mod.descriptor_drift(server, schema_dir=mutated) == [
        "fleet_status: description differs from fleet_status.json"
    ]


def test_descriptions_are_present_for_every_tool(cfg: Config) -> None:
    for tool in _list_tools(cfg):
        assert tool.description and len(tool.description) > 40, tool.name


# --- snapshot / findings / status ---------------------------------------------------


def test_snapshot_returns_an_envelope(cfg: Config, tmp_path: Path) -> None:
    is_error, payload, _ = _call(cfg, "fleet_snapshot", {}, tmp_path)
    assert is_error is False
    assert payload["signal"] == "fleet.snapshot"
    assert payload["state"] in {"ok", "stale", "unreachable", "empty", "unknown"}
    assert "homes" in payload["value"]
    assert payload["schema_version"]


def test_status_reports_the_home(cfg: Config, tmp_path: Path) -> None:
    is_error, payload, _ = _call(cfg, "fleet_status", {}, tmp_path)
    assert is_error is False
    assert payload["signal"] == "fleet.status"
    assert payload["value"]["count"] >= 1


def test_findings_document_shape(cfg: Config, tmp_path: Path) -> None:
    is_error, payload, _ = _call(cfg, "fleet_findings", {"all_findings": True}, tmp_path)
    assert is_error is False
    assert payload["signal"] == "fleet.findings"
    value = payload["value"]
    assert set(value) == {"findings", "counts", "total", "truncated", "all_findings"}
    assert isinstance(value["findings"], list)


def test_status_applies_and_echoes_board_since_and_limit(home: Home, tmp_path: Path) -> None:
    """§6.3 common params: an *in-scope* board (plus limit) is answered, and the answer says so."""
    cfg = Config.from_mapping({"homes": [str(home.root)], "boards": {"include": ["kanban-x"]}})
    _, payload, _ = _call(cfg, "fleet_status", {"board": "kanban-x", "limit": 1}, tmp_path)
    assert payload["signal"] == "fleet.status"
    value = payload["value"]
    assert value["filters"] == {
        "node": None,
        "board": "kanban-x",
        "limit": 1,
        "truncated": False,
    }
    assert "filters_note" not in value  # in-scope: no denial marker
    assert all(row["boards"] == [] for row in value["nodes"])


def test_status_out_of_scope_board_filter_is_not_echoed(home: Home, tmp_path: Path) -> None:
    """m3s-M1 / RV-M1 R-B4-1: a denied board filter is never echoed, only marked.

    The filter names a board outside ``boards.include``; the response must not carry that
    slug anywhere (echo, reason, source, rows), must not surface foreign board data, and
    must still tell a machine that a filter was requested-but-denied (not "no filter").
    """
    denied = "alpha-seek"
    cfg = Config.from_mapping({"homes": [str(home.root)], "boards": {"include": ["hermes-maint"]}})
    is_error, payload, text = _call(cfg, "fleet_status", {"board": denied}, tmp_path)
    assert is_error is False
    assert payload["signal"] == "fleet.status"
    value = payload["value"]
    # Never echoed: the name appears nowhere in the serialized envelope.
    assert denied not in json.dumps(payload, sort_keys=True)
    assert denied not in text
    assert value["filters"]["board"] is None
    # Machine-visible marker distinguishes "filter denied" from "no filter requested".
    assert value["filters_note"] == "board_out_of_scope"
    # And zero foreign board data was read.
    assert [row["boards"] for row in value["nodes"]] == [[] for _ in value["nodes"]]


def test_status_no_board_filter_has_no_denial_marker(home: Home, tmp_path: Path) -> None:
    """The reverse of m3s-M1: omitting ``board`` is not a denial and echoes no marker."""
    cfg = Config.from_mapping({"homes": [str(home.root)], "boards": {"include": ["hermes-maint"]}})
    _, payload, _ = _call(cfg, "fleet_status", {}, tmp_path)
    value = payload["value"]
    assert value["filters"]["board"] is None
    assert "filters_note" not in value


def test_status_does_not_offer_a_history_window(cfg: Config) -> None:
    """Status reads the present; ``since`` is history and lives in findings/sessions."""
    props = json.loads((SCHEMA_DIR / "fleet_status.json").read_text(encoding="utf-8"))
    assert "since" not in props["inputSchema"]["properties"]


def test_status_limit_truncates_rows(home: Home, tmp_path: Path) -> None:
    second = Home(tmp_path / "home2")
    con2 = second.build()
    second.add_session(con2, "t1", started=BASE, last=BASE)
    many = Config.from_mapping(
        {
            "homes": [str(home.root), str(second.root)],
            "sessions": {"allow_profiles": ["alpha"]},
        }
    )
    _, payload, _ = _call(many, "fleet_status", {"limit": 1}, tmp_path)
    assert payload["value"]["count"] == 1
    assert payload["value"]["filters"]["truncated"] is True
    assert payload["value"]["filters"]["limit"] == 1


def test_status_rows_expose_the_real_collector_profile_names(tmp_path: Path) -> None:
    """m31a-01 / issue #6: rows must carry the names `collect_profiles` actually publishes.

    Deliberately wired through the real pipeline (``Home`` on disk -> ``collect_profiles`` ->
    ``NodeSnapshot`` -> the ``fleet_status`` handler) rather than a hand-built envelope, so a
    future change to the published section shape fails here instead of silently emptying the
    field again. The old builder read ``value["items"]``, a key no collector ever writes.
    """
    holder = Home(tmp_path / "home")
    holder.build(other_profiles=("beta",)).close()
    cfg = Config.from_mapping(
        {
            "homes": [str(holder.root)],
            # Positive control: both fixture profiles are explicitly in scope, so the
            # published list must still contain both after FM-34a gating (the regression
            # this guards is an over-eager gate, not the leak).
            "sessions": {"allow_profiles": ["alpha", "beta"]},
        }
    )

    is_error, payload, _ = _call(cfg, "fleet_status", {}, tmp_path)
    assert is_error is False
    row = payload["value"]["nodes"][0]
    assert row["profiles"] == ["alpha", "beta"]
    assert row["profiles_state"] == "ok"


def test_status_absent_profiles_dir_reads_as_empty_not_verified(tmp_path: Path) -> None:
    """No profiles directory: the list is empty *and* the state says so (never ``ok``)."""
    home = tmp_path / "home"
    home.mkdir()
    cfg = Config.from_mapping({"homes": [str(home)]})

    _, payload, _ = _call(cfg, "fleet_status", {}, tmp_path)
    row = payload["value"]["nodes"][0]
    assert row["profiles"] == []
    assert row["profiles_state"] == "empty"


@pytest.mark.skipif(
    not hasattr(os, "geteuid") or os.geteuid() == 0,
    reason="POSIX directory permissions are unenforceable as root / on this platform",
)
def test_status_unreadable_profiles_dir_does_not_claim_an_empty_inventory(tmp_path: Path) -> None:
    """A directory we cannot read yields ``[]`` but must say ``unreachable``, not ``ok``."""
    holder = Home(tmp_path / "home")
    holder.build().close()
    profiles_dir = holder.root / "profiles"
    profiles_dir.chmod(0o000)
    try:
        cfg = Config.from_mapping({"homes": [str(holder.root)]})
        _, payload, _ = _call(cfg, "fleet_status", {}, tmp_path)
    finally:
        profiles_dir.chmod(0o700)
    row = payload["value"]["nodes"][0]
    assert row["profiles"] == []
    assert row["profiles_state"] == "unreachable"


def test_profile_names_accept_every_published_section_shape() -> None:
    """The section may reach the row builder wrapped, unwrapped, or bare (see m2c-01)."""
    from hermes_fleetwatch.mcp_server import tools as tool_impl

    inner = {
        "signal": "profiles.status",
        "state": "ok",
        "value": {"profiles": [{"name": "beta"}, {"name": "alpha"}], "count": 2},
    }
    assert tool_impl._profile_names({"profiles": inner}) == ["alpha", "beta"]
    assert tool_impl._profile_names(inner) == ["alpha", "beta"]
    assert tool_impl._profile_names({"profiles": [{"name": "alpha"}], "count": 1}) == ["alpha"]
    assert tool_impl._profile_names(None) == []
    assert tool_impl._profile_names({"profiles": {"signal": "profiles.status"}}) == []
    assert tool_impl._profile_names({"profiles": inner}) == ["alpha", "beta"]


def test_unknown_node_is_a_coded_result_not_an_exception(cfg: Config, tmp_path: Path) -> None:
    is_error, payload, _ = _call(cfg, "fleet_status", {"node": "ghost"}, tmp_path)
    assert is_error is False
    assert payload["state"] == "unknown"
    assert payload["code"] == "E_SCHEMA_MISMATCH"


# --- session tools ------------------------------------------------------------------


def test_sessions_list_passes_the_envelope_through(cfg: Config, tmp_path: Path) -> None:
    is_error, payload, _ = _call(cfg, "fleet_sessions", {"profile": "alpha"}, tmp_path)
    assert is_error is False
    assert payload["signal"] == "sessions.list"
    assert payload["state"] == "ok"
    assert [row["id"] for row in payload["value"]["sessions"]] == ["s3", "s2", "s1"]


def test_sessions_node_must_name_the_single_home(cfg: Config, tmp_path: Path) -> None:
    """§6.3 ``node``: a name that is not this server's home is refused, never silently ignored."""
    is_error, payload, _ = _call(
        cfg, "fleet_sessions", {"profile": "alpha", "node": "ghost"}, tmp_path
    )
    assert is_error is False
    assert payload["state"] == "unknown"
    assert payload["value"]["items"] == []


def test_session_messages_honours_max_chars(cfg: Config, tmp_path: Path) -> None:
    _, wide, wide_text = _call(
        cfg, "fleet_session_messages", {"profile": "alpha", "session": "s1"}, tmp_path
    )
    _, narrow, narrow_text = _call(
        cfg,
        "fleet_session_messages",
        {"profile": "alpha", "session": "s1", "max_chars": 4},
        tmp_path,
    )
    assert narrow["state"] == "ok"
    assert len(narrow_text) < len(wide_text)
    first = narrow["value"]["messages"][0]["content"]
    assert len(first) <= 4 and first != wide["value"]["messages"][0]["content"]
    assert wide["value"]["count"] == narrow["value"]["count"]


def test_session_messages_include_inactive_requires_the_flag(
    home: Home, cfg: Config, tmp_path: Path
) -> None:
    home.add_message(home.con, "s1", "user", "rotated away", ts=BASE + 3, active=0)
    _, default, _ = _call(
        cfg, "fleet_session_messages", {"profile": "alpha", "session": "s1"}, tmp_path
    )
    _, widened, _ = _call(
        cfg,
        "fleet_session_messages",
        {"profile": "alpha", "session": "s1", "include_inactive": True},
        tmp_path,
    )
    assert widened["value"]["count"] == default["value"]["count"] + 1


def test_denied_profile_is_not_found_not_forbidden(cfg: Config, tmp_path: Path) -> None:
    is_error, payload, _ = _call(cfg, "fleet_sessions", {"profile": "ghost"}, tmp_path)
    assert is_error is False, "a policy denial must not become a protocol error"
    # QA-001 (FM-34a): unified deny code — ``ghost`` is outside the allowlist and would
    # also be an absent directory, so it must read as "not found", never "forbidden".
    assert payload["code"] == "E_NOT_FOUND"
    assert payload["state"] == "unreachable"
    assert payload["value"] is None
    assert payload["source"] == ""


def test_denied_and_unknown_profile_are_indistinguishable(
    cfg: Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # ``read_at`` is the only wall-clock field in the envelope and is stamped from
    # ``core.envelope``'s ``time.time()``. Two otherwise-identical denials read across a
    # second boundary differ there alone — a timing artifact, not a profile leak. Freeze
    # just that clock reference so the whole-envelope equality below stays a real
    # assertion instead of a flaky one; no field is normalized or excluded.
    frozen = 1_700_000_000
    monkeypatch.setattr(core_mod, "time", types.SimpleNamespace(time=lambda: float(frozen)))
    denied = _call(cfg, "fleet_sessions", {"profile": "ghost"}, tmp_path)[1]
    absent = _call(cfg, "fleet_sessions", {"profile": "beta"}, tmp_path)[1]
    assert denied == absent
    # The seam must not silently drop the field: both reads carry the frozen stamp.
    assert denied["read_at"] == frozen
    assert absent["read_at"] == frozen


def test_redaction_survives_the_mcp_layer(cfg: Config, tmp_path: Path) -> None:
    _, payload, text = _call(
        cfg,
        "fleet_session_messages",
        {"profile": "alpha", "session": "s1", "tools": "results"},
        tmp_path,
    )
    assert ALPHA_SECRET not in text
    assert GITHUB_SECRET not in text
    assert "hunter2" not in text
    assert "REDACTED" in text
    assert payload["state"] == "ok"


def test_tool_result_bodies_stay_withheld_by_default(cfg: Config, tmp_path: Path) -> None:
    _, payload, text = _call(
        cfg, "fleet_session_messages", {"profile": "alpha", "session": "s1"}, tmp_path
    )
    assert "TOOL BODY" not in text
    roles = [row["role"] for row in payload["value"]["messages"]]
    assert roles == ["user", "assistant", "tool"]


def test_session_messages_continuation_pages_the_stored_body_over_the_wire(
    home: Home, cfg: Config, tmp_path: Path
) -> None:
    body = "".join(f"{i:04d}" for i in range(0, 2375))  # 9500 chars
    mid = home.add_message(home.con, "s1", "user", body, ts=BASE + 3)
    first = _call(
        cfg,
        "fleet_session_messages",
        {"profile": "alpha", "session": "s1", "message": mid},
        tmp_path,
    )
    is_error, payload, text = first
    assert is_error is False
    value = payload["value"]
    assert value["message"]["id"] == mid
    assert "messages" not in value  # row paging and content paging stay separate
    assert len(value["content_chunk"]) == 4000
    assert value["has_more_content"] is True
    assert value["next_content_offset"] == 4000
    assert value["content_complete"] is False
    assert re.fullmatch(r"[0-9a-f]{16}", value["content_token"])
    assert value["units"]["chunk_cap_chars"] == 4000
    assert body.startswith(value["content_chunk"])

    pieces = [value["content_chunk"]]
    offset, token = value["next_content_offset"], value["content_token"]
    while True:
        _, page, _ = _call(
            cfg,
            "fleet_session_messages",
            {
                "profile": "alpha",
                "session": "s1",
                "message": mid,
                "content_offset": offset,
                "content_token": token,
            },
            tmp_path,
        )
        assert page["state"] == "ok"
        assert page["value"]["has_more_content"] is (
            page["value"]["next_content_offset"] is not None
        )
        pieces.append(page["value"]["content_chunk"])
        if not page["value"]["has_more_content"]:
            break
        offset, token = page["value"]["next_content_offset"], page["value"]["content_token"]
    assert "".join(pieces) == body
    assert len(pieces) >= 3
    assert ALPHA_SECRET not in text and "TOOL BODY" not in text


def test_session_messages_continuation_errors_keep_their_codes_over_the_wire(
    home: Home, cfg: Config, tmp_path: Path
) -> None:
    mid = home.add_message(home.con, "s1", "user", "q" * 50, ts=BASE + 3)
    is_error, payload, _ = _call(
        cfg,
        "fleet_session_messages",
        {"profile": "alpha", "session": "s1", "content_offset": 10},
        tmp_path,
    )
    assert is_error is False
    assert payload["code"] == "E_PARSE"
    assert payload["value"] is None

    _, first, _ = _call(
        cfg,
        "fleet_session_messages",
        {"profile": "alpha", "session": "s1", "message": mid},
        tmp_path,
    )
    token = first["value"]["content_token"]
    home.con.execute("UPDATE messages SET content = ? WHERE id = ?", ("r" * 60, mid))
    home.con.commit()
    is_error, stale, _ = _call(
        cfg,
        "fleet_session_messages",
        {
            "profile": "alpha",
            "session": "s1",
            "message": mid,
            "content_offset": 10,
            "content_token": token,
        },
        tmp_path,
    )
    assert is_error is False
    assert stale["code"] == "E_CONTENT_STALE"
    assert "restart from content_offset 0" in stale["reason"]
    assert "content_chunk" not in json.dumps(stale)

    # A tool-role body is withheld, with its own code, never a chunk or a token.
    tool_mid = home.add_message(
        home.con, "s1", "tool", f"TOOL BODY {GITHUB_SECRET}", ts=BASE + 4, tool_name="terminal"
    )
    _, withheld, withheld_text = _call(
        cfg,
        "fleet_session_messages",
        {"profile": "alpha", "session": "s1", "message": tool_mid},
        tmp_path,
    )
    assert withheld["state"] == "ok"
    assert withheld["code"] == "E_CONTENT_WITHHELD"
    assert "TOOL BODY" not in withheld_text
    assert GITHUB_SECRET not in withheld_text
    assert "content_token" not in json.dumps(withheld)


def test_session_messages_continuation_matches_over_memory_stdio_and_http(
    home: Home, cfg: Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mid = home.add_message(home.con, "s1", "user", "s" * 4500, ts=BASE + 3)
    # Memory and HTTP share this process, so freeze their clock for an exact comparison.
    # The stdio subprocess has its own clock; only ``read_at`` is normalised there.
    monkeypatch.setattr(core_mod, "time", types.SimpleNamespace(time=lambda: 1_700_000_000.0))
    continuation_args = {
        "profile": "alpha",
        "session": "s1",
        "message": mid,
        "content_offset": 4000,
        "content_limit": 4000,
    }
    legacy_args = {"profile": "alpha", "session": "s1"}

    _, through_memory, _ = _call(cfg, "fleet_session_messages", continuation_args, tmp_path)
    _, legacy_memory, _ = _call(cfg, "fleet_session_messages", legacy_args, tmp_path)

    server = server_mod.build_server(
        cfg, host="127.0.0.1", port=8765, tmp_root=tmp_path / "scratch"
    )
    app = server.streamable_http_app()
    open_stream = streamable_http_mod.streamablehttp_client

    def factory(*_args: Any, **_kwargs: Any) -> Any:
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8765"
        )

    async def go_http() -> dict[str, Any]:
        seen: dict[str, Any] = {}
        async with server.session_manager.run():
            async with open_stream("http://127.0.0.1:8765/mcp", httpx_client_factory=factory) as (
                read,
                write,
                _,
            ):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    for name, arguments in (
                        ("continuation", continuation_args),
                        ("legacy", legacy_args),
                    ):
                        result = await session.call_tool("fleet_session_messages", arguments)
                        assert result.isError is False, name
                        text = "".join(getattr(item, "text", "") or "" for item in result.content)
                        seen[name] = json.loads(text)
        return seen

    through_http = asyncio.run(go_http())
    assert through_http["continuation"] == through_memory
    assert through_http["legacy"] == legacy_memory
    assert through_http["continuation"]["value"]["content_chunk"] == "s" * 500
    assert through_http["continuation"]["value"]["content_complete"] is True

    # Real stdio leg: a subprocess with this worktree on PYTHONPATH, so the comparison
    # exercises the actual stdio transport rather than a second in-process client.
    config_path = tmp_path / "mcp-stdio.json"
    config_path.write_text(cfg.to_json(), encoding="utf-8")
    env = {
        **os.environ,
        "PYTHONPATH": str(Path(core_mod.__file__).resolve().parents[2]),
        "HERMES_FLEETWATCH_CONFIG": str(config_path),
    }
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "hermes_fleetwatch.mcp_server", "--config", str(config_path)],
        env=env,
    )

    async def go_stdio() -> dict[str, Any]:
        seen: dict[str, Any] = {}
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                for name, arguments in (
                    ("continuation", continuation_args),
                    ("legacy", legacy_args),
                ):
                    result = await session.call_tool("fleet_session_messages", arguments)
                    assert result.isError is False, name
                    text = "".join(getattr(item, "text", "") or "" for item in result.content)
                    seen[name] = json.loads(text)
        return seen

    through_stdio = asyncio.run(go_stdio())

    def without_clock(document: dict[str, Any]) -> dict[str, Any]:
        stripped = dict(document)
        stripped.pop("read_at", None)
        return stripped

    assert without_clock(through_stdio["continuation"]) == without_clock(through_memory)
    assert without_clock(through_stdio["legacy"]) == without_clock(legacy_memory)
    assert without_clock(through_stdio["continuation"])["value"]["content_chunk"] == "s" * 500


def test_limit_is_clamped_and_echoed(cfg: Config, tmp_path: Path) -> None:
    _, payload, _ = _call(
        cfg, "fleet_session_messages", {"profile": "alpha", "session": "s1", "limit": 500}, tmp_path
    )
    assert payload["value"]["limit"] == 100
    assert payload["value"]["limit_requested"] == 500


def test_search_returns_hits(cfg: Config, tmp_path: Path) -> None:
    _, payload, _ = _call(
        cfg, "fleet_session_search", {"profile": "alpha", "query": "hello"}, tmp_path
    )
    assert payload["signal"] == "sessions.search"
    assert payload["state"] == "ok"


def test_search_with_broken_fts_syntax_still_answers(cfg: Config, tmp_path: Path) -> None:
    is_error, payload, _ = _call(
        cfg, "fleet_session_search", {"profile": "alpha", "query": 'a AND "unterminated'}, tmp_path
    )
    assert is_error is False
    assert payload["state"] in {"ok", "empty", "unknown"}


def test_relations_are_recorded_only(cfg: Config, tmp_path: Path) -> None:
    _, payload, _ = _call(
        cfg, "fleet_session_relations", {"profile": "alpha", "session": "s2"}, tmp_path
    )
    assert payload["signal"] == "sessions.relations"
    assert payload["state"] == "ok"


def test_multi_home_config_refuses_session_reads(tmp_path: Path, home: Home) -> None:
    other = tmp_path / "other"
    other.mkdir()
    cfg = Config.from_mapping(
        {"homes": [str(home.root), str(other)], "sessions": {"allow_profiles": ["alpha"]}}
    )
    is_error, payload, _ = _call(cfg, "fleet_sessions", {"profile": "alpha"}, tmp_path)
    assert is_error is False
    assert payload["state"] == "unknown"
    assert "exactly one HERMES_HOME" in payload["reason"]


def test_serverinfo_reports_the_fleetwatch_version(cfg: Config) -> None:
    """M3b-m3: serverInfo.version used to be the SDK's (1.30.0), not this package's."""
    from hermes_fleetwatch import __version__

    server = server_mod.build_server(cfg)
    options = server._mcp_server.create_initialization_options()  # noqa: SLF001
    assert options.server_name == "hermes-fleetwatch"
    assert options.server_version == __version__
    assert options.server_version != "1.30.0"


def test_internal_errors_arrive_redacted(
    cfg: Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """M3b-m2: the isError path carried ``str(exc)`` verbatim, bypassing redaction."""
    secret = "sk-proj-" + "A" * 40

    def boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError(f"driver exploded while opening /tmp/x with key {secret}")

    monkeypatch.setattr(server_mod.tool_impl, "collect_local", boom)
    is_error, payload, text = _call(cfg, "fleet_snapshot", {}, tmp_path)
    assert is_error is True
    assert secret not in text
    assert "REDACTED" in text
    assert "driver exploded" in text  # the useful part survives
    assert payload == {}


REPO_ROOT = Path(__file__).resolve().parents[1]

DOC_PATHS = [
    Path(__file__).resolve().parents[1] / "README.md",
    *sorted((Path(__file__).resolve().parents[1] / "docs").glob("*.md")),
]

#: A shell line that exports the token arms the HTTP examples in the block below it.
_TOKEN_EXPORT = "HERMES_FLEETWATCH_TOKEN"


def _documented_launch_lines() -> list[tuple[str, str, bool]]:
    """Every documented ``uv run ... hermes-fleetwatch-mcp`` invocation, per doc page.

    Each entry is ``(page, command, token_exported)``. ``token_exported`` tracks the ``export``
    line that precedes the command *inside the same fenced block*, because a README example is
    copied as a block: a command that only works after its neighbouring ``export`` is fine, a
    command that fails on its own is the thing this test is looking for. Backslash continuations
    are joined; ``$(...)`` substitutions and ``<placeholder>`` tokens are skipped because only a
    reader can fill them in.
    """
    found: list[tuple[str, str, bool]] = []
    for path in DOC_PATHS:
        exported = False
        lines = path.read_text(encoding="utf-8").splitlines()
        index = 0
        while index < len(lines):
            raw = lines[index]
            index += 1
            line = raw.strip()
            while line.endswith("\\") and index < len(lines):
                line = line[:-1].rstrip() + " " + lines[index].strip()
                index += 1
            if line.startswith("```"):
                exported = False
                continue
            if line.startswith("export ") and _TOKEN_EXPORT in line:
                exported = True
                continue
            if not line.startswith("uv run") or "hermes-fleetwatch-mcp" not in line:
                continue
            if "<" in line or "$(" in line:
                continue
            found.append((path.name, line, exported))
    return found


def test_docs_document_at_least_a_few_launch_commands() -> None:
    assert len(_documented_launch_lines()) >= 5


@pytest.mark.parametrize(
    ("page", "line", "token_exported"),
    _documented_launch_lines(),
    ids=lambda value: str(value)[:44],
)
def test_every_documented_launch_command_parses(
    page: str,
    line: str,
    token_exported: bool,
    home: Home,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """M3b-M1: no documented command may be rejected.

    ``--check`` is appended so the documented lifetime (a foreground server) is never entered;
    every flag, in the documented order, on whichever page the reader is looking at, is what a
    copy-paste would run. The environment mirrors the block: the token is present when the
    block exports one, absent otherwise — which is also what makes the loopback/``--insecure``
    examples behave as docs/chatgpt-connect.md describes.
    """
    env = _documented_env(home.root, token_exported)
    tokens = shlex.split(line)
    argv = tokens[tokens.index("hermes-fleetwatch-mcp") + 1 :]
    argv = [_shell_expand(item, home.root) for item in argv]
    assert page
    assert server_mod.main([*argv, "--check"], environ=env) == 0
    capsys.readouterr()


def _documented_env(home_root: Path, token_exported: bool) -> dict[str, str]:
    """The environment a reader's shell would hand the process — and nothing else.

    Pinned rather than inherited: a developer's exported token must not make a token-less
    example pass, and a runner's ``HOME`` must not change what a home path resolves to.
    """
    env: dict[str, str] = {"PATH": _documented_path(), "HOME": str(home_root)}
    if token_exported:
        env[_TOKEN_EXPORT] = "documented-token"
    return env


def _documented_path() -> str:
    """A PATH with ``uv`` and the system — and deliberately **not** this checkout's ``.venv/bin``.

    The test process runs inside ``uv run``, which puts the project's ``.venv/bin`` on ``PATH``.
    Inheriting that would let a documented command find ``hermes-fleetwatch-mcp`` by name and
    hide exactly the bug this pins (m3f-M1: ``Failed to spawn`` outside the checkout).
    """
    uv = shutil.which("uv")
    assert uv is not None, "uv must be on PATH to run the documented commands"
    return os.pathsep.join([str(Path(uv).parent), "/usr/bin", "/bin", "/usr/sbin", "/sbin"])


def _shell_expand(token: str, home_root: Path) -> str:
    """Expand the tokens a shell would expand before the process saw ``argv``.

    ``shlex`` does not do tilde or variable expansion, and the docs deliberately use
    ``$FLEETWATCH_REPO`` and ``$HOME`` so they work from any directory. Point them at the
    checkout and the fixture home the way a reader's shell would.
    """
    documented_homes = {
        "~/.hermes",
        "$HOME/.hermes",
        "${HOME}/.hermes",
        "/Users/you/.hermes",
        str(Path("~/.hermes").expanduser()),
    }
    if token in documented_homes:
        return str(home_root)
    if token in {"$FLEETWATCH_REPO", "${FLEETWATCH_REPO}", "/absolute/path/to/hermes-monitor/repo"}:
        return str(REPO_ROOT)
    return token


@pytest.mark.parametrize(
    ("page", "line", "token_exported"),
    _documented_launch_lines(),
    ids=lambda value: str(value)[:44],
)
@pytest.mark.parametrize("cwd_kind", ["home", "scratch"])
def test_every_documented_launch_command_runs_from_any_directory(
    page: str, line: str, token_exported: bool, cwd_kind: str, tmp_path: Path
) -> None:
    """m3f-M1: the docs used to fail outside the checkout (``Failed to spawn``).

    This runs the documented text through ``bash``, with the documented ``FLEETWATCH_REPO``
    exported, from a directory that is **not** the repo: a tunnel client or desktop MCP client
    launches servers from its own cwd, and a shell can sit anywhere. Without
    ``uv run --directory`` this fails with ``error: Failed to spawn`` — the bug this pins.
    """
    fake_home = tmp_path / "fake-home"
    (fake_home / ".hermes").mkdir(parents=True)  # a reader's home exists; the DB need not
    scratch = tmp_path / "elsewhere"
    scratch.mkdir()
    # README commands are written "from the checkout" (the sync step needs a project); the
    # guide's are written to run anywhere, including from a client's own working directory.
    cwd = REPO_ROOT if page == "README.md" else (fake_home if cwd_kind == "home" else scratch)
    if page == "README.md":
        assert cwd == REPO_ROOT  # the page's stated contract: run from the checkout
    else:
        assert REPO_ROOT != cwd and REPO_ROOT not in cwd.parents

    script = ["set -euo pipefail"]
    if token_exported:
        script.append(f"export {_TOKEN_EXPORT}=documented-token")
    script.append(f"{line} --check")
    env = {
        "PATH": _documented_path(),
        "HOME": str(fake_home),
        "FLEETWATCH_REPO": str(REPO_ROOT),
        # Reuse the cache this test is already running out of: no network, no re-download.
        "UV_CACHE_DIR": os.environ.get("UV_CACHE_DIR", str(Path.home() / ".cache" / "uv")),
        "UV_PYTHON_DOWNLOADS": "never",
    }
    result = subprocess.run(
        ["bash", "-c", "\n".join(script)], cwd=cwd, env=env, capture_output=True, text=True
    )
    assert result.returncode == 0, (
        page,
        line,
        cwd_kind,
        result.stdout[-2000:],
        result.stderr[-2000:],
    )
    summary = json.loads(result.stdout)
    assert summary["server"] == "hermes-fleetwatch"
    assert "Failed to spawn" not in result.stderr


def test_documented_repo_paths_exist() -> None:
    """No fictional files in the docs: every repo-relative path a page cites must exist."""
    # Only repo-rooted citations count: a bare filename may legitimately name agent state
    # (``auth.json``, ``cron/jobs.json``) that lives in a HERMES_HOME, not in this repo.
    repo_roots = ("src/", "tests/", "docs/", "schema/", "scripts/")
    missing: list[str] = []
    for path in DOC_PATHS:
        text = path.read_text(encoding="utf-8")
        for cited in re.findall(r"`([A-Za-z0-9_./-]+\.(?:py|json|md|toml|sh))`", text):
            if "<" in cited or not cited.startswith(repo_roots):
                continue
            candidates = [path.parent / cited, REPO_ROOT / cited]
            candidates.append(REPO_ROOT / "src" / "hermes_fleetwatch" / cited)
            if not any(candidate.exists() for candidate in candidates):
                missing.append(f"{path.name}: {cited}")
    assert not missing, f"documented paths that do not exist: {missing}"


def _documented_codex_mcp_add_lines() -> list[tuple[str, str]]:
    """Every documented ``codex mcp add … -- uv run … hermes-fleetwatch-mcp`` recipe.

    The main extractor follows only lines that begin ``uv run`` (it runs them under a scrubbed
    PATH where ``codex`` is absent), so the Codex registration form is checked here: take the
    command after the ``--`` separator — exactly what ``codex mcp add`` would spawn — and prove
    that inner command parses. Placeholder forms a reader must edit (``<...>``, ``$(...)``) are
    skipped, the same way the uv extractor skips them.
    """
    found: list[tuple[str, str]] = []
    for path in DOC_PATHS:
        for raw in path.read_text(encoding="utf-8").splitlines():
            line = raw.strip().lstrip("$ ").strip()
            if "codex mcp add" not in line or "hermes-fleetwatch-mcp" not in line:
                continue
            if "<" in line or "$(" in line or " -- " not in line:
                continue
            found.append((path.name, line.split(" -- ", 1)[1]))
    return found


def test_docs_document_the_codex_mcp_add_form() -> None:
    """§0/§4.2 promise a Codex registration recipe; keep at least one exact one."""
    assert _documented_codex_mcp_add_lines(), "docs should show `codex mcp add … -- uv run …`"


@pytest.mark.parametrize(
    ("page", "inner"),
    _documented_codex_mcp_add_lines(),
    ids=lambda value: str(value)[:44],
)
def test_documented_codex_mcp_add_inner_command_parses(
    page: str, inner: str, home: Home, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The command Codex would spawn must be one this server accepts."""
    tokens = shlex.split(inner)
    argv = tokens[tokens.index("hermes-fleetwatch-mcp") + 1 :]
    # Codex spawns the inner command directly (no shell), so a reader edits literal paths. Point
    # the config placeholder at a real file and resolve the home the same way the uv tests do.
    cfg_path = tmp_path / "fleetwatch.json"
    cfg_path.write_text(json.dumps({"homes": [str(home.root)]}), encoding="utf-8")
    resolved: list[str] = []
    i = 0
    while i < len(argv):
        if argv[i] == "--config":
            resolved.extend(["--config", str(cfg_path)])
            i += 2
            continue
        resolved.append(_shell_expand(argv[i], home.root))
        i += 1
    assert page
    assert server_mod.main([*resolved, "--check"], environ=_documented_env(home.root, False)) == 0
    capsys.readouterr()


# --- launcher -----------------------------------------------------------------------


def test_check_mode_prints_a_summary_without_serving(
    cfg: Config, home: Home, capsys: pytest.CaptureFixture[str]
) -> None:
    before = sorted(path.name for path in home.root.rglob("*"))
    code = server_mod.main(["--check", "--homes", str(home.root), "--transport", "stdio"])
    assert code == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["transport"] == "stdio"
    assert summary["tools"] == list(TOOL_NAMES)
    assert sorted(path.name for path in home.root.rglob("*")) == before


def test_check_resolves_the_listener_policy_before_serving(
    home: Home, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """``--check`` reports the listener policy; serving is what enforces it.

    ``--check`` opens no socket, so a missing token or an unacknowledged public bind is a fact
    about how a later start would behave (``would_start: false`` plus the refusal text), not a
    reason for the dry run to fail. Enforcement stays on the serving path — asserted below —
    because that is where a listener would actually exist.
    """
    monkeypatch.setenv("HERMES_FLEETWATCH_TOKEN", "s3cret")
    base = ["--check", "--homes", str(home.root), "--transport", "streamable-http"]

    assert server_mod.main([*base, "--host", "0.0.0.0"]) == 0
    plan = json.loads(capsys.readouterr().out)["http"]
    assert plan["would_start"] is False
    assert "i-know-this-is-public" in plan["refusal"]

    assert server_mod.main([*base, "--host", "0.0.0.0", "--i-know-this-is-public"]) == 0
    plan = json.loads(capsys.readouterr().out)["http"]
    assert plan == {
        "host": "0.0.0.0",
        "port": 8765,
        "auth": "HERMES_FLEETWATCH_TOKEN",
        "would_start": True,
    }

    monkeypatch.delenv("HERMES_FLEETWATCH_TOKEN")
    assert server_mod.main([*base, "--insecure"]) == 0
    assert json.loads(capsys.readouterr().out)["http"]["auth"] == "none"
    assert server_mod.main([*base, "--insecure", "--host", "0.0.0.0"]) == 0
    plan = json.loads(capsys.readouterr().out)["http"]
    assert plan["would_start"] is False
    assert "without a bearer token" in plan["refusal"]

    # stdio needs no listener policy at all
    assert server_mod.main(["--check", "--homes", str(home.root), "--transport", "stdio"]) == 0
    assert "http" not in json.loads(capsys.readouterr().out)


def test_a_refused_listener_still_fails_the_start_path(
    home: Home, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The dry run reports; starting refuses — the exit code is the wrapper's contract."""
    monkeypatch.setenv("HERMES_FLEETWATCH_TOKEN", "s3cret")
    started: list[str] = []
    monkeypatch.setattr(server_mod, "_serve_http", lambda *a, **k: started.append("http"))
    argv = ["--homes", str(home.root), "--transport", "http", "--host", "0.0.0.0"]
    assert server_mod.main(argv) == server_mod.EXIT_CONFIG
    assert "i-know-this-is-public" in capsys.readouterr().err
    assert started == []


def test_check_is_hermetic_against_the_ambient_environment(
    home: Home, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """CI parity: the launcher reads the environment it is given, not the runner's.

    A token in the developer's shell must not make a token-less documented command pass, and a
    ``HOME`` that does not exist must not make a valid command fail. ``environ`` pins both.
    """
    monkeypatch.setenv("HERMES_FLEETWATCH_TOKEN", "ambient-shell-token")
    monkeypatch.setenv("HERMES_FLEETWATCH_CONFIG", "/nonexistent/config.json")
    code = server_mod.main(
        ["--check", "--homes", str(home.root), "--transport", "http", "--port", "8765"],
        environ={"HOME": str(home.root), "PATH": "/usr/bin"},
    )
    assert code == 0
    plan = json.loads(capsys.readouterr().out)["http"]
    assert plan["would_start"] is False
    assert "without a bearer token" in plan["refusal"]


def test_http_from_config_dispatches_to_the_http_path(
    home: Home, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``http.enabled: true`` in the config file serves HTTP without any flag (DESIGN §6.4)."""
    monkeypatch.setenv("TOK", "s3cret")
    config_path = tmp_path / "config.json"
    config_path.write_text(
        json.dumps(
            {
                "homes": [str(home.root)],
                "sessions": {"allow_profiles": ["alpha"]},
                "http": {"enabled": True, "host": "127.0.0.1", "port": 8765, "auth_env": "TOK"},
            }
        ),
        encoding="utf-8",
    )
    served: list[bool] = []
    monkeypatch.setattr(server_mod, "_serve_http", lambda *a, **kw: served.append(True))
    assert server_mod.main(["--config", str(config_path)]) == 0
    assert served == [True]


def test_stdio_transport_is_the_default(cfg: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str | None] = []
    monkeypatch.setattr(
        server_mod.FastMCP, "run", lambda self, transport=None, **kw: seen.append(transport)
    )
    server_mod.run_stdio(cfg)
    assert seen == ["stdio"]


def test_http_serving_wraps_the_app_in_the_bearer_gate(
    cfg: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict[str, Any] = {}

    fake = types.SimpleNamespace(run=lambda app, **kw: captured.update(app=app, kw=kw))
    monkeypatch.setitem(sys.modules, "uvicorn", fake)
    server_mod._serve_http(
        cfg,
        resolve_http_auth("127.0.0.1", "TOK", environ={"TOK": "s3cret"}),
        types.SimpleNamespace(host=None, port=None),
        tmp_root=None,
    )
    assert isinstance(captured["app"], BearerAuthMiddleware)
    assert captured["kw"]["host"] == "127.0.0.1"


def test_config_errors_and_missing_extra_have_distinct_codes() -> None:
    """M3b-m1: rc 4 means "install the extra", rc 5 means "fix the config", never both."""
    from hermes_fleetwatch import mcp_server

    assert mcp_server.EXIT_MISSING_EXTRA == 4
    assert server_mod.EXIT_CONFIG == 5


def test_documented_stdio_flag_is_accepted(home: Home, capsys: pytest.CaptureFixture[str]) -> None:
    """README quickstart passes ``--stdio``; it must be a real flag, not rc 2 (M3b-M1)."""
    assert server_mod.main(["--check", "--homes", str(home.root), "--stdio"]) == 0
    assert json.loads(capsys.readouterr().out)["transport"] == "stdio"


@pytest.mark.parametrize("spelling", ["http", "streamable-http"])
def test_transport_accepts_both_http_spellings(
    spelling: str, home: Home, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """DESIGN §6.2 says ``--transport http``; the SDK spelling is streamable-http (M3b-M1)."""
    monkeypatch.setenv("HERMES_FLEETWATCH_TOKEN", "s3cret")
    code = server_mod.main(
        ["--check", "--homes", str(home.root), "--transport", spelling, "--port", "8799"]
    )
    assert code == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["transport"] == "streamable-http"
    assert summary["http"]["port"] == 8799


def test_stdio_and_http_flags_conflict(home: Home) -> None:
    with pytest.raises(SystemExit) as info:
        server_mod.main(["--check", "--homes", str(home.root), "--stdio", "--http"])
    assert info.value.code == 2


def test_public_bind_attempt_reaches_uvicorn_only_with_the_acknowledgement(
    home: Home, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """M3b-m6: exercise the non-loopback path end to end without opening a socket.

    A real ``0.0.0.0`` bind in CI is a firewall/port-contention hazard on a shared runner, so
    the bind attempt is checked at the seam where the resolved address is handed to uvicorn
    (uvicorn is replaced with a recorder) — the refusal path is proven by ``EXIT_CONFIG`` and
    the absence of any call. The auth-layer rules are unit-tested separately.
    """
    monkeypatch.setenv("HERMES_FLEETWATCH_TOKEN", "s3cret")
    binds: list[dict[str, Any]] = []
    fake = types.SimpleNamespace(run=lambda app, **kw: binds.append(kw))
    monkeypatch.setitem(sys.modules, "uvicorn", fake)

    argv = ["--homes", str(home.root), "--transport", "http", "--host", "0.0.0.0", "--port", "8798"]
    assert server_mod.main(argv) == server_mod.EXIT_CONFIG
    assert binds == []
    assert "i-know-this-is-public" in capsys.readouterr().err

    assert server_mod.main([*argv, "--i-know-this-is-public"]) == 0
    assert len(binds) == 1
    assert binds[0]["host"] == "0.0.0.0"
    assert binds[0]["port"] == 8798


def test_config_is_required(capsys: pytest.CaptureFixture[str]) -> None:
    assert server_mod.main([]) == server_mod.EXIT_CONFIG
    assert "refusing to guess" in capsys.readouterr().err


# --- auth ---------------------------------------------------------------------------


def _scope(headers: list[tuple[bytes, bytes]]) -> dict[str, Any]:
    return {"type": "http", "headers": headers, "method": "POST", "path": "/mcp"}


class _Recorder:
    def __init__(self) -> None:
        self.status: int | None = None
        self.passed = False

    async def app(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        self.passed = True
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"{}"})

    async def send(self, message: dict[str, Any]) -> None:
        if message["type"] == "http.response.start":
            self.status = int(message["status"])


async def _receive() -> dict[str, Any]:  # pragma: no cover - never awaited by the middleware
    return {"type": "http.request", "body": b"", "more_body": False}


def _dispatch(headers: list[tuple[bytes, bytes]]) -> _Recorder:
    recorder = _Recorder()
    middleware = BearerAuthMiddleware(recorder.app, "s3cret")
    asyncio.run(middleware(_scope(headers), _receive, recorder.send))
    return recorder


@pytest.mark.parametrize(
    "headers",
    [
        [],
        [(b"authorization", b"")],
        [(b"authorization", b"Bearer")],
        [(b"authorization", b"Bearer ")],
        [(b"authorization", b"Bearer wrong")],
        [(b"authorization", b"Bearer s3cret ")],
        [(b"authorization", b"Basic s3cret")],
        [(b"authorization", b"s3cret")],
    ],
)
def test_http_requests_without_the_token_get_401(headers: list[tuple[bytes, bytes]]) -> None:
    recorder = _dispatch(headers)
    assert recorder.status == 401
    assert recorder.passed is False


def test_http_requests_with_the_token_reach_the_app() -> None:
    recorder = _dispatch([(b"authorization", b"Bearer s3cret")])
    assert recorder.passed is True
    assert recorder.status == 200


def test_a_non_http_scope_is_never_gated() -> None:
    recorder = _Recorder()
    middleware = BearerAuthMiddleware(recorder.app, "s3cret")
    asyncio.run(middleware({"type": "lifespan"}, _receive, recorder.send))
    assert recorder.passed is True


@pytest.mark.parametrize(
    ("host", "expected"),
    [
        ("127.0.0.1", True),
        ("::1", True),
        ("localhost", True),
        ("10.0.0.5", False),
        ("0.0.0.0", False),
    ],
)
def test_is_loopback(host: str, expected: bool) -> None:
    assert is_loopback(host) is expected


def test_token_comes_from_the_named_env_var() -> None:
    auth = resolve_http_auth("127.0.0.1", "TOK", environ={"TOK": "abc"})
    assert auth.token == "abc"
    assert auth.requires_token is True


def test_loopback_without_a_token_needs_the_insecure_flag() -> None:
    with pytest.raises(HttpAuthError):
        resolve_http_auth("127.0.0.1", "TOK", environ={})
    auth = resolve_http_auth("127.0.0.1", "TOK", insecure=True, environ={})
    assert auth.token is None


def test_a_present_token_still_guards_an_insecure_loopback_listener() -> None:
    """``--insecure`` means "no token needed", not "ignore the token you have".

    A tunnel client cannot send a header, so exporting the token and then expecting an open
    listener would fail every call with 401; this pins the precedence and names the trap in
    docs/chatgpt-connect.md.
    """
    auth = resolve_http_auth("127.0.0.1", "TOK", insecure=True, environ={"TOK": "s3cret"})
    assert auth.token == "s3cret"


def test_public_bind_without_a_token_is_refused_even_with_insecure() -> None:
    with pytest.raises(HttpAuthError):
        resolve_http_auth("0.0.0.0", "TOK", environ={})
    with pytest.raises(HttpAuthError):
        resolve_http_auth("0.0.0.0", "TOK", insecure=True, environ={})


def test_public_bind_needs_the_explicit_acknowledgement_even_with_a_token() -> None:
    with pytest.raises(HttpAuthError):
        resolve_http_auth("0.0.0.0", "TOK", environ={"TOK": "abc"})
    auth = resolve_http_auth("0.0.0.0", "TOK", allow_public=True, environ={"TOK": "abc"})
    assert auth.token == "abc"


def test_auth_env_is_selectable() -> None:
    assert resolve_http_auth("127.0.0.1", "FLEET_TOKEN", environ={"FLEET_TOKEN": "x"}).token == "x"


def test_blank_env_value_counts_as_missing() -> None:
    with pytest.raises(HttpAuthError):
        resolve_http_auth("127.0.0.1", "TOK", environ={"TOK": "   "})


# --- dependency isolation -----------------------------------------------------------


def test_importing_the_mcp_package_does_not_import_the_sdk() -> None:
    code = (
        "import sys\n"
        "import hermes_fleetwatch.mcp_server\n"
        "loaded = sorted(m for m in sys.modules if m == 'mcp' or m.startswith('mcp.'))\n"
        "assert not loaded, loaded\n"
        "print('ok')\n"
    )
    import subprocess

    run = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=False, timeout=120
    )
    assert run.returncode == 0, run.stderr


# --- kanban: fleet_boards / fleet_tasks (FM-32a.4.1) --------------------------------
#
# The fixtures are synthetic kanban databases copied into the same throwaway home the other
# MCP tests use. Nothing here reads a real Hermes home, an auth file or an env file.

KANBAN_SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    title TEXT,
    body TEXT,
    status TEXT,
    assignee TEXT,
    priority TEXT,
    created_by TEXT,
    created_at INTEGER,
    started_at INTEGER,
    completed_at INTEGER,
    last_heartbeat_at INTEGER,
    result TEXT
);
CREATE TABLE IF NOT EXISTS task_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT,
    kind TEXT,
    created_at INTEGER,
    payload TEXT,
    run_id TEXT
);
CREATE TABLE IF NOT EXISTS task_comments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT,
    author TEXT,
    body TEXT,
    created_at INTEGER
);
"""


def _kanban(home: Home, slug: str, rows: list[tuple[Any, ...]] = ()) -> Path:
    path = home.root / "kanban" / "boards" / slug / "kanban.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path)
    try:
        con.execute("PRAGMA journal_mode=WAL")
        con.executescript(KANBAN_SCHEMA)
        con.executemany(
            "INSERT INTO tasks (id, title, status, assignee, priority, created_by,"
            " created_at, last_heartbeat_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
        con.commit()
    finally:
        con.close()
    return path


def _wal_kanban(
    home: Home,
    slug: str,
    rows: list[tuple[Any, ...]] = (),
    *,
    comments: list[tuple[Any, ...]] | tuple[()] = (),
    events: list[tuple[Any, ...]] | tuple[()] = (),
) -> Path:
    """A board with an uncheckpointed ``-wal`` and no ``-shm``, as a crashed writer leaves it.

    The db + ``-wal`` are staged while a writer holds them; closing the writer removes
    both sidecars, so they are put back afterwards. That leaves the directory in the one
    state where a live ``mode=ro`` open creates a ``-shm`` — the sidecar the copy tier
    must never create.
    """
    path = home.root / "kanban" / "boards" / slug / "kanban.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    stage = home.root / ".kanban-stage"
    stage.mkdir()
    con = sqlite3.connect(path)
    try:
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA wal_autocheckpoint=0")
        con.executescript(KANBAN_SCHEMA)
        con.executemany(
            "INSERT INTO tasks (id, title, status, assignee, priority, created_by,"
            " created_at, last_heartbeat_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
        _insert_children(con, comments=comments, events=events)
        con.commit()
        shutil.copy2(path, stage / "kanban.db")
        shutil.copy2(path.with_name("kanban.db-wal"), stage / "kanban.db-wal")
    finally:
        con.close()
    for name in ("kanban.db", "kanban.db-wal"):
        shutil.copy2(stage / name, path.parent / name)
    shutil.rmtree(stage)
    assert (path.parent / "kanban.db-wal").exists()
    assert not (path.parent / "kanban.db-shm").exists()
    return path


def _insert_children(
    con: sqlite3.Connection,
    *,
    comments: list[tuple[Any, ...]] | tuple[()] = (),
    events: list[tuple[Any, ...]] | tuple[()] = (),
) -> None:
    """Seed ``task_comments``/``task_events`` on an open board connection (FM-32a.4.3)."""
    con.executemany(
        "INSERT INTO task_comments (task_id, author, body, created_at) VALUES (?, ?, ?, ?)",
        comments,
    )
    con.executemany(
        "INSERT INTO task_events (task_id, kind, created_at, payload, run_id)"
        " VALUES (?, ?, ?, ?, ?)",
        events,
    )


def _child_rows(
    home: Home,
    slug: str,
    *,
    comments: list[tuple[Any, ...]] | tuple[()] = (),
    events: list[tuple[Any, ...]] | tuple[()] = (),
) -> None:
    con = sqlite3.connect(_board_db(home, slug))
    try:
        _insert_children(con, comments=comments, events=events)
        con.commit()
    finally:
        con.close()


def _dir_digest(path: Path) -> str:
    """sha256 over every file in a board directory, names included, in name order."""
    digest = hashlib.sha256()
    for entry in sorted(path.iterdir()):
        if entry.is_file():
            digest.update(entry.name.encode("utf-8"))
            digest.update(entry.read_bytes())
    return digest.hexdigest()


def _task(row: int, title: str | None = None, *, status: str = "running") -> tuple[Any, ...]:
    return (
        f"t{row}",
        title if title is not None else f"task {row}",
        status,
        "alice",
        "P1",
        "bob",
        BASE + row,
        BASE + row + 5,
    )


def _kanban_cfg(home: Home, include: list[str], **kanban: Any) -> Config:
    return Config.from_mapping(
        {"homes": [str(home.root)], "boards": {"include": include}, "kanban": kanban}
    )


def test_kanban_tools_are_advertised_over_stdio_and_http(cfg: Config) -> None:
    """One registry, two transports: the HTTP handshake must advertise the same 18 tools."""
    server = server_mod.build_server(cfg, host="127.0.0.1", port=8765)
    app = server.streamable_http_app()

    # ``streamablehttp_client`` is the deprecated-but-supported entry point that still takes an
    # ``httpx_client_factory``; the newer spelling wants an httpx2 client, so the ASGI transport
    # is supplied through the factory instead.
    entry_point = "streamablehttp_client"
    open_stream = getattr(streamable_http_mod, entry_point)

    def factory(*_args: Any, **_kwargs: Any) -> Any:
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8765"
        )

    async def go() -> dict[str, Any]:
        async with server.session_manager.run():
            async with open_stream("http://127.0.0.1:8765/mcp", httpx_client_factory=factory) as (
                read,
                write,
                _,
            ):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    listed = await session.list_tools()
                    return {
                        tool.name: tool.model_dump(by_alias=True)["inputSchema"]
                        for tool in listed.tools
                    }

    over_http = asyncio.run(go())
    assert list(over_http) == list(TOOL_NAMES)
    assert {"fleet_boards", "fleet_tasks"} <= set(over_http)
    over_stdio = {
        tool.name: tool.model_dump(by_alias=True)["inputSchema"] for tool in _list_tools(cfg)
    }
    assert over_http == over_stdio


def test_boards_lists_only_the_allowlist(home: Home, tmp_path: Path) -> None:
    _kanban(home, "alpha", [_task(1), _task(2, status="done")])
    _kanban(home, "beta", [_task(3)])  # on disk, not allowlisted
    cfg = _kanban_cfg(home, ["alpha"])
    is_error, payload, _ = _call(cfg, "fleet_boards", {}, tmp_path)
    assert is_error is False
    assert payload["signal"] == "kanban.boards"
    assert payload["state"] == "ok"
    value = payload["value"]
    assert value["allowlist"] == ["alpha"]
    assert [board["board"] for board in value["boards"]] == ["alpha"]
    board = value["boards"][0]
    assert board["state"] == "ok"
    assert board["counts_by_status"] == {"done": 1, "running": 1}
    assert board["task_count"] == 2
    assert board["last_activity_at"] == BASE + 2
    assert board["host"]["node_id"]
    assert board["profile"] == "home"


def test_boards_missing_db_is_a_coded_row_not_an_empty_list(home: Home, tmp_path: Path) -> None:
    """missing != empty: an allowlisted board with no database is a row with a code."""
    cfg = _kanban_cfg(home, ["ghost"])
    is_error, payload, _ = _call(cfg, "fleet_boards", {}, tmp_path)
    assert is_error is False
    assert payload["state"] == "unreachable"
    assert payload["code"] in {"E_NOT_FOUND", "E_UNAVAILABLE"}
    boards = payload["value"]["boards"]
    assert len(boards) == 1
    assert boards[0]["board"] == "ghost"
    assert boards[0]["state"] == "unreachable"
    assert boards[0]["code"] == payload["code"]


def test_boards_empty_allowlist_is_empty_not_a_failure(home: Home, tmp_path: Path) -> None:
    cfg = _kanban_cfg(home, [])
    is_error, payload, _ = _call(cfg, "fleet_boards", {}, tmp_path)
    assert is_error is False
    assert payload["state"] == "empty"
    assert payload["value"]["boards"] == []
    assert payload["value"]["count"] == 0


def test_tasks_pages_with_offset(home: Home, tmp_path: Path) -> None:
    _kanban(home, "alpha", [_task(1), _task(2), _task(3)])
    cfg = _kanban_cfg(home, ["alpha"])
    _, first, _ = _call(cfg, "fleet_tasks", {"board": "alpha", "limit": 2}, tmp_path)
    value = first["value"]
    assert first["state"] == "ok"
    assert [row["id"] for row in value["tasks"]] == ["t3", "t2"]
    assert value["has_more"] is True
    assert value["next_offset"] == 2
    assert value["limit"] == 2 and value["limit_requested"] == 2

    _, second, _ = _call(cfg, "fleet_tasks", {"board": "alpha", "limit": 2, "offset": 2}, tmp_path)
    value = second["value"]
    assert [row["id"] for row in value["tasks"]] == ["t1"]
    assert value["has_more"] is False
    assert value["next_offset"] is None


def test_tasks_clamps_limit_over_the_hard_cap(home: Home, tmp_path: Path) -> None:
    _kanban(home, "alpha", [_task(1)])
    cfg = _kanban_cfg(home, ["alpha"])
    is_error, payload, _ = _call(cfg, "fleet_tasks", {"board": "alpha", "limit": 1000}, tmp_path)
    assert is_error is False
    value = payload["value"]
    assert value["limit"] == 500
    assert value["limit_requested"] == 1000
    assert value["limit_clamped"] is True
    assert value["truncated"] is True


def test_tasks_redacts_titles(home: Home, tmp_path: Path) -> None:
    _kanban(home, "alpha", [_task(1, f"rotate {ALPHA_SECRET} now")])
    cfg = _kanban_cfg(home, ["alpha"])
    _, payload, _ = _call(cfg, "fleet_tasks", {"board": "alpha"}, tmp_path)
    title = payload["value"]["tasks"][0]["title"]
    assert ALPHA_SECRET not in title
    assert "REDACTED" in title


def test_tasks_refuses_a_board_outside_the_allowlist_without_disclosing_it(
    home: Home, tmp_path: Path
) -> None:
    """A board that exists and a board that does not must be indistinguishable (E_FORBIDDEN)."""
    _kanban(home, "outside", [_task(1)])
    cfg = _kanban_cfg(home, ["alpha"])
    _, existing, _ = _call(cfg, "fleet_tasks", {"board": "outside"}, tmp_path)
    _, missing, _ = _call(cfg, "fleet_tasks", {"board": "no-such-board"}, tmp_path)
    for payload in (existing, missing):
        assert payload["state"] == "unreachable"
        assert payload["code"] == "E_FORBIDDEN"
        assert payload["value"]["tasks"] == []
        assert "not allowed" in payload["reason"]
    assert existing["reason"].replace("'outside'", "'X'") == missing["reason"].replace(
        "'no-such-board'", "'X'"
    )


def test_tasks_allowlisted_board_without_a_database_is_not_found(
    home: Home, tmp_path: Path
) -> None:
    cfg = _kanban_cfg(home, ["alpha"])
    _, payload, _ = _call(cfg, "fleet_tasks", {"board": "alpha"}, tmp_path)
    assert payload["state"] == "unreachable"
    assert payload["code"] == "E_NOT_FOUND"


def test_tasks_byte_budget_drops_the_tail(home: Home, tmp_path: Path) -> None:
    long_title = "x" * 300
    _kanban(home, "alpha", [_task(row, long_title) for row in range(1, 321)])
    cfg = _kanban_cfg(home, ["alpha"])
    _, payload, _ = _call(cfg, "fleet_tasks", {"board": "alpha", "limit": 500}, tmp_path)
    value = payload["value"]
    assert payload["state"] == "ok"
    assert payload["code"] == "E_KANBAN_LIMIT_TRUNCATED"
    assert value["truncated"] is True
    assert value["dropped"] > 0
    assert value["count"] < 320
    assert value["has_more"] is True
    assert value["next_offset"] == value["count"]


def test_tasks_byte_budget_pages_to_completion_without_dupes_or_skips(
    home: Home, tmp_path: Path
) -> None:
    """Drive the 65,536-byte budget to completion: every task delivered exactly once."""
    total = 600
    long_title = "x" * 300
    _kanban(home, "alpha", [_task(row, long_title) for row in range(1, total + 1)])
    cfg = _kanban_cfg(home, ["alpha"])
    seen: list[str] = []
    offset = 0
    pages = 0
    while True:
        is_error, payload, _ = _call(
            cfg, "fleet_tasks", {"board": "alpha", "limit": 500, "offset": offset}, tmp_path
        )
        assert is_error is False
        value = payload["value"]
        assert payload["state"] == "ok"
        assert value["offset"] == offset
        ids = [row["id"] for row in value["tasks"]]
        # The first row of a page is always kept, so every page must make progress.
        assert ids, "a budgeted page must still deliver at least one row"
        pages += 1
        assert pages < 20, "pagination must terminate long before this"
        if pages == 1:
            assert payload["code"] == "E_KANBAN_LIMIT_TRUNCATED"
            assert value["dropped"] > 0
        seen.extend(ids)
        if not value["has_more"]:
            assert value["next_offset"] is None
            assert value["truncated"] is False
            assert value["dropped"] == 0
            assert payload["code"] is None
            break
        assert value["next_offset"] == offset + len(ids)
        offset = value["next_offset"]
    assert pages > 1, "the fixture must exceed one 64 KiB page"
    assert len(seen) == total
    assert len(set(seen)) == total
    assert seen == [f"t{row}" for row in range(total, 0, -1)]


def test_kanban_tools_report_disabled_rather_than_empty(home: Home, tmp_path: Path) -> None:
    cfg = _kanban_cfg(home, ["alpha"], enabled=False)
    _, boards, _ = _call(cfg, "fleet_boards", {}, tmp_path)
    _, tasks, _ = _call(cfg, "fleet_tasks", {"board": "alpha"}, tmp_path)
    for payload in (boards, tasks):
        assert payload["state"] == "unknown"
        assert payload["code"] == "E_KANBAN_DISABLED"


def test_boards_reports_an_unreadable_database_as_unavailable(home: Home, tmp_path: Path) -> None:
    """A present database that cannot be read is ``E_UNAVAILABLE``, never ``E_NOT_FOUND``."""
    broken = home.root / "kanban" / "boards" / "alpha" / "kanban.db"
    broken.parent.mkdir(parents=True)
    broken.write_bytes(b"this is not a sqlite database")
    cfg = _kanban_cfg(home, ["alpha"])
    _, payload, _ = _call(cfg, "fleet_boards", {}, tmp_path)
    board = payload["value"]["boards"][0]
    assert board["db_present"] is True
    assert board["state"] == "unreachable"
    assert board["code"] == "E_UNAVAILABLE"
    assert payload["state"] == "unreachable"
    assert payload["code"] == "E_UNAVAILABLE"


def test_boards_unreadable_rows_report_null_counts_never_zero(home: Home, tmp_path: Path) -> None:
    """missing != empty in the numbers too: an unread row's counts are null, not 0/{}."""
    _kanban(home, "alpha", [_task(1), _task(2, status="done")])
    broken = home.root / "kanban" / "boards" / "broken" / "kanban.db"
    broken.parent.mkdir(parents=True)
    broken.write_bytes(b"not a sqlite database either")
    cfg = _kanban_cfg(home, ["alpha", "ghost", "broken"])
    is_error, payload, _ = _call(cfg, "fleet_boards", {}, tmp_path)
    assert is_error is False
    rows = {row["board"]: row for row in payload["value"]["boards"]}
    assert set(rows) == {"alpha", "ghost", "broken"}

    healthy = rows["alpha"]
    assert healthy["state"] == "ok"
    assert healthy["counts_by_status"] == {"done": 1, "running": 1}
    assert healthy["task_count"] == 2
    assert healthy["last_activity_at"] == BASE + 2
    assert healthy["duplicate_homes"] is False

    for slug, code in (("ghost", "E_NOT_FOUND"), ("broken", "E_UNAVAILABLE")):
        row = rows[slug]
        assert row["state"] == "unreachable"
        assert row["code"] == code
        assert row["task_count"] is None, f"{slug}: an unread board has no task count"
        assert row["task_count"] != 0
        assert row["counts_by_status"] is None, f"{slug}: an unread board has no status counts"
        assert row["counts_by_status"] != {}
        assert row["last_activity_at"] is None
        assert row["tier"] is None
    # The envelope still reports the worst row, and its code is the row's code.
    assert payload["state"] == "unreachable"
    assert payload["code"] in {"E_NOT_FOUND", "E_UNAVAILABLE"}


def test_tasks_reports_an_unreadable_database_as_unavailable(home: Home, tmp_path: Path) -> None:
    broken = home.root / "kanban" / "boards" / "alpha" / "kanban.db"
    broken.parent.mkdir(parents=True)
    broken.write_bytes(b"still not sqlite")
    cfg = _kanban_cfg(home, ["alpha"])
    _, payload, _ = _call(cfg, "fleet_tasks", {"board": "alpha"}, tmp_path)
    assert payload["state"] == "unreachable"
    assert payload["code"] == "E_UNAVAILABLE"
    assert payload["value"]["tasks"] == []


def test_tasks_rejects_a_limit_below_one_as_a_domain_outcome(home: Home, tmp_path: Path) -> None:
    _kanban(home, "alpha", [_task(1)])
    cfg = _kanban_cfg(home, ["alpha"])
    is_error, payload, _ = _call(cfg, "fleet_tasks", {"board": "alpha", "limit": 0}, tmp_path)
    assert is_error is False
    assert payload["state"] == "unknown"
    assert payload["code"] == "E_PARSE"


def test_boards_honours_exclude_over_include(home: Home, tmp_path: Path) -> None:
    _kanban(home, "alpha", [_task(1)])
    _kanban(home, "beta", [_task(2)])
    cfg = Config.from_mapping(
        {
            "homes": [str(home.root)],
            "boards": {"include": ["alpha", "beta"], "exclude": ["beta"]},
        }
    )
    _, payload, _ = _call(cfg, "fleet_boards", {}, tmp_path)
    assert payload["value"]["allowlist"] == ["alpha"]
    assert [board["board"] for board in payload["value"]["boards"]] == ["alpha"]
    _, tasks, _ = _call(cfg, "fleet_tasks", {"board": "beta"}, tmp_path)
    assert tasks["code"] == "E_FORBIDDEN"


def test_boards_all_allowlisted_boards_empty_is_ok_not_empty(home: Home, tmp_path: Path) -> None:
    """An allowlisted board that exists and holds no tasks is a row, not "no board read"."""
    _kanban(home, "quiet")
    cfg = _kanban_cfg(home, ["quiet"])
    is_error, payload, _ = _call(cfg, "fleet_boards", {}, tmp_path)
    assert is_error is False
    assert payload["state"] == "ok"
    assert payload["code"] is None
    assert payload["reason"] == ""
    value = payload["value"]
    assert value["count"] == 1
    assert value["allowlist"] == ["quiet"]
    assert value["boards"][0]["board"] == "quiet"
    assert value["boards"][0]["state"] == "empty"
    assert "no board was read" not in payload["reason"]


def test_boards_reads_a_wal_active_board_through_the_copy_tier(home: Home, tmp_path: Path) -> None:
    """A live-WAL board is read from the private copy: tier=copy, no ``-shm`` created."""
    path = _wal_kanban(home, "alpha", [_task(1)])
    cfg = _kanban_cfg(home, ["alpha"])
    is_error, payload, _ = _call(cfg, "fleet_boards", {}, tmp_path)
    assert is_error is False
    board = payload["value"]["boards"][0]
    assert board["state"] == "ok"
    assert board["tier"] == "copy"
    assert board["task_count"] == 1
    assert not (path.parent / "kanban.db-shm").exists()
    assert (path.parent / "kanban.db-wal").exists()


def test_tasks_reads_a_wal_active_board_through_the_copy_tier(home: Home, tmp_path: Path) -> None:
    path = _wal_kanban(home, "alpha", [_task(1), _task(2)])
    cfg = _kanban_cfg(home, ["alpha"])
    is_error, payload, _ = _call(cfg, "fleet_tasks", {"board": "alpha"}, tmp_path)
    assert is_error is False
    assert payload["state"] == "ok"
    assert payload["value"]["tier"] == "copy"
    assert [row["id"] for row in payload["value"]["tasks"]] == ["t2", "t1"]
    assert not (path.parent / "kanban.db-shm").exists()
    assert (path.parent / "kanban.db-wal").exists()


def test_boards_lists_a_duplicate_slug_once_under_the_first_home(
    home: Home, tmp_path: Path
) -> None:
    """Same slug under two homes: fleet_boards lists it once and flags it; tasks refuses."""
    first = home
    second = Home(tmp_path / "second")
    _kanban(first, "alpha", [_task(1)])
    _kanban(second, "alpha", [_task(2)])
    include = ["alpha"]

    def run(homes: list[Home]) -> dict[str, Any]:
        cfg = Config.from_mapping(
            {"homes": [str(item.root) for item in homes], "boards": {"include": include}}
        )
        _, payload, _ = _call(cfg, "fleet_boards", {}, tmp_path)
        return payload

    payload = run([first, second])
    assert payload["state"] == "ok"
    value = payload["value"]
    assert value["allowlist"] == ["alpha"]
    assert value["count"] == 1
    assert [row["board"] for row in value["boards"]] == ["alpha"]
    row = value["boards"][0]
    assert row["home"] == str(first.root)
    assert row["duplicate_homes"] is True
    assert row["state"] == "ok"
    assert row["task_count"] == 1

    # Resolution follows cfg.homes order, not the order boards were created in.
    swapped = run([second, first])["value"]["boards"][0]
    assert swapped["home"] == str(second.root)
    assert swapped["duplicate_homes"] is True
    assert swapped["task_count"] == 1

    # The complementary policy: the task read refuses to choose between the two homes.
    cfg = Config.from_mapping(
        {"homes": [str(first.root), str(second.root)], "boards": {"include": include}}
    )
    _, tasks, _ = _call(cfg, "fleet_tasks", {"board": "alpha"}, tmp_path)
    assert tasks["state"] == "unknown"
    assert tasks["code"] == "E_KANBAN_SCOPE_AMBIGUOUS"
    assert tasks["value"]["tasks"] == []

    # A board that exists under exactly one home is not flagged.
    _kanban(second, "beta", [_task(3)])
    cfg = Config.from_mapping(
        {
            "homes": [str(first.root), str(second.root)],
            "boards": {"include": ["alpha", "beta"]},
        }
    )
    _, mixed, _ = _call(cfg, "fleet_boards", {}, tmp_path)
    by_board = {row["board"]: row for row in mixed["value"]["boards"]}
    assert by_board["alpha"]["duplicate_homes"] is True
    assert by_board["beta"]["duplicate_homes"] is False
    assert by_board["beta"]["home"] == str(second.root)


def test_excluded_and_unknown_boards_share_one_forbidden_wording(
    home: Home, tmp_path: Path
) -> None:
    """``boards.exclude`` did the subtraction; the reason must not blame ``include``."""
    _kanban(home, "beta", [_task(1)])
    cfg = Config.from_mapping(
        {
            "homes": [str(home.root)],
            "boards": {"include": ["alpha", "beta"], "exclude": ["beta"]},
        }
    )
    _, excluded, _ = _call(cfg, "fleet_tasks", {"board": "beta"}, tmp_path)
    _, unknown, _ = _call(cfg, "fleet_tasks", {"board": "never-known"}, tmp_path)
    for payload in (excluded, unknown):
        assert payload["state"] == "unreachable"
        assert payload["code"] == "E_FORBIDDEN"
        assert "board policy" in payload["reason"]
        assert "boards.include" not in payload["reason"]
    assert excluded["reason"].replace("'beta'", "'X'") == unknown["reason"].replace(
        "'never-known'", "'X'"
    )


# --- kanban: fleet_task_detail / fleet_workers (FM-32a.4.2) -------------------------
#
# Same synthetic-home discipline as the tools above: a throwaway board per test, no real
# Hermes home, no auth file, no env file. ``task_runs`` is created with the live board's
# claim columns (ended_at, started_at, last_heartbeat_at, claim_expires, worker_pid) so the
# reader is exercised against the shape it meets in production — and ``task_links`` is the
# real many-to-many parent/child table, not a ``parent_id`` column the live schema lacks.

KANBAN_CLAIM_SCHEMA = """
CREATE TABLE IF NOT EXISTS task_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    profile TEXT,
    step_key TEXT,
    status TEXT NOT NULL,
    claim_lock TEXT,
    claim_expires INTEGER,
    worker_pid INTEGER,
    worker_started_at INTEGER,
    max_runtime_seconds INTEGER,
    last_heartbeat_at INTEGER,
    started_at INTEGER,
    ended_at INTEGER,
    outcome TEXT,
    summary TEXT,
    metadata TEXT,
    error TEXT
);
CREATE TABLE IF NOT EXISTS task_links (
    parent_id TEXT NOT NULL,
    child_id TEXT NOT NULL
);
"""


def _board_db(home: Home, slug: str) -> Path:
    return home.root / "kanban" / "boards" / slug / "kanban.db"


def _extend_board(
    home: Home,
    slug: str,
    *,
    body: tuple[str, str] | None = None,
    links: list[tuple[str, str]] = (),
    runs: list[tuple[Any, ...]] = (),
) -> None:
    con = sqlite3.connect(_board_db(home, slug))
    try:
        con.executescript(KANBAN_CLAIM_SCHEMA)
        if body is not None:
            con.execute("UPDATE tasks SET body = ? WHERE id = ?", (body[1], body[0]))
        con.executemany("INSERT INTO task_links (parent_id, child_id) VALUES (?, ?)", links)
        con.executemany(
            "INSERT INTO task_runs (task_id, profile, status, claim_lock, claim_expires,"
            " worker_pid, last_heartbeat_at, started_at, ended_at, outcome)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            runs,
        )
        con.commit()
    finally:
        con.close()


def test_task_detail_returns_the_row_excerpt_and_counts_only(home: Home, tmp_path: Path) -> None:
    _kanban(home, "alpha", [_task(1, "fix the thing")])
    now = int(time.time())
    _extend_board(
        home,
        "alpha",
        body=("t1", "a body that stays out of fleet_tasks"),
        links=[("t1", "t9"), ("t8", "t1")],
        runs=[("t1", "maint-lead", "completed", None, None, None, now, now - 60, now - 30, "ok")],
    )
    cfg = _kanban_cfg(home, ["alpha"])
    is_error, payload, _ = _call(
        cfg, "fleet_task_detail", {"board": "alpha", "task_id": "t1"}, tmp_path
    )
    assert is_error is False
    assert payload["signal"] == "kanban.task_detail"
    assert payload["state"] == "ok"
    task = payload["value"]["task"]
    assert task["id"] == "t1"
    assert task["title"] == "fix the thing"
    assert task["body"] == "a body that stays out of fleet_tasks"
    assert task["body_chars"] == len("a body that stays out of fleet_tasks")
    assert task["body_truncated"] is False
    assert task["status"] == "running"
    assert task["assignee"] == "alice"
    assert task["created_by"] == "bob"
    assert task["created_at"] == BASE + 1
    assert task["updated_at"] == BASE + 6  # created + 5 heartbeat, the newest stamp
    assert payload["value"]["parents"] == ["t8"]
    assert payload["value"]["children"] == ["t9"]
    assert payload["value"]["links_available"] is True
    # Part 3 owns bodies; this tool answers numbers only.
    assert payload["value"]["comment_count"] == 0
    assert payload["value"]["event_count"] == 0
    assert "comments" not in payload["value"]
    assert "events" not in payload["value"]
    assert payload["value"]["tier"] == "copy"
    assert payload["value"]["body_budget_chars"] == 2000


def test_task_detail_unknown_id_is_not_found_never_an_empty_success(
    home: Home, tmp_path: Path
) -> None:
    _kanban(home, "alpha", [_task(1)])
    cfg = _kanban_cfg(home, ["alpha"])
    _, payload, _ = _call(cfg, "fleet_task_detail", {"board": "alpha", "task_id": "nope"}, tmp_path)
    assert payload["state"] == "unreachable"
    assert payload["code"] == "E_NOT_FOUND"
    assert "does not exist" in payload["reason"]
    assert payload["value"]["task"] is None


def test_task_detail_gate_is_the_fleet_tasks_gate(home: Home, tmp_path: Path) -> None:
    _kanban(home, "outside", [_task(1)])
    cfg = _kanban_cfg(home, ["alpha"])
    _, detail, _ = _call(cfg, "fleet_task_detail", {"board": "outside", "task_id": "t1"}, tmp_path)
    _, tasks, _ = _call(cfg, "fleet_tasks", {"board": "outside"}, tmp_path)
    assert detail["code"] == tasks["code"] == "E_FORBIDDEN"
    assert detail["reason"].replace("'outside'", "'X'") == tasks["reason"].replace(
        "'outside'", "'X'"
    )

    # Allowlisted but no database: E_NOT_FOUND, exactly as fleet_tasks answers.
    _, missing, _ = _call(cfg, "fleet_task_detail", {"board": "alpha", "task_id": "t1"}, tmp_path)
    _, missing_tasks, _ = _call(cfg, "fleet_tasks", {"board": "alpha"}, tmp_path)
    assert missing["code"] == missing_tasks["code"] == "E_NOT_FOUND"


def test_task_detail_requires_a_non_empty_task_id(home: Home, tmp_path: Path) -> None:
    _kanban(home, "alpha", [_task(1)])
    cfg = _kanban_cfg(home, ["alpha"])
    _, payload, _ = _call(cfg, "fleet_task_detail", {"board": "alpha", "task_id": "   "}, tmp_path)
    assert payload["state"] == "unknown"
    assert payload["code"] == "E_PARSE"
    assert "task_id" in payload["reason"]


def test_task_detail_body_is_redacted_and_clipped_at_the_documented_budget(
    home: Home, tmp_path: Path
) -> None:
    pem = "-----BEGIN RSA PRIVATE KEY-----\nMIIEow\n-----END RSA PRIVATE KEY-----"
    _kanban(home, "alpha", [_task(1)])
    _extend_board(home, "alpha", body=("t1", f"{pem}\n" + "x" * 3000))
    cfg = _kanban_cfg(home, ["alpha"])
    _, payload, _ = _call(cfg, "fleet_task_detail", {"board": "alpha", "task_id": "t1"}, tmp_path)
    task = payload["value"]["task"]
    assert "BEGIN RSA PRIVATE KEY" not in task["body"]
    assert "REDACTED" in task["body"]
    assert task["body_truncated"] is True
    assert len(task["body"]) == 2000
    assert task["body_chars"] >= 3000
    assert payload["value"]["body_budget_chars"] == 2000


def test_task_detail_unreadable_database_is_unavailable(home: Home, tmp_path: Path) -> None:
    broken = _board_db(home, "alpha")
    broken.parent.mkdir(parents=True)
    broken.write_bytes(b"definitely not sqlite")
    cfg = _kanban_cfg(home, ["alpha"])
    _, payload, _ = _call(cfg, "fleet_task_detail", {"board": "alpha", "task_id": "t1"}, tmp_path)
    assert payload["state"] == "unreachable"
    assert payload["code"] == "E_UNAVAILABLE"


def test_task_detail_caps_each_link_list_and_reports_what_it_withheld(
    home: Home, tmp_path: Path
) -> None:
    """6,000 edges per direction: the lists are capped, counted, and the document stays small.

    The reviewer's fixture produced an 85,665-byte document while the byte guard only dropped
    the body, so the cap has to be a count on the list itself: ``task_links`` is many-to-many
    and a synthetic board can hold arbitrarily many edges on either side of one task.
    """
    _kanban(home, "alpha", [_task(1)])
    links = [("t1", f"c{index:05d}") for index in range(6000)]
    links += [(f"p{index:05d}", "t1") for index in range(6000)]
    _extend_board(home, "alpha", links=links)
    cfg = _kanban_cfg(home, ["alpha"])
    _, payload, _ = _call(cfg, "fleet_task_detail", {"board": "alpha", "task_id": "t1"}, tmp_path)
    value = payload["value"]
    assert payload["state"] == "ok"
    assert payload["code"] == "E_KANBAN_LIMIT_TRUNCATED"
    assert value["links_limit"] == 500
    assert len(value["parents"]) == len(value["children"]) == 500
    assert value["parents"][0] == "p00000"
    assert value["parents_total"] == value["children_total"] == 6000
    assert value["parents_truncated"] is True
    assert value["children_truncated"] is True
    assert value["parents_dropped"] == value["children_dropped"] == 5500
    assert value["links_truncated"] is True
    assert "withheld" in payload["reason"]
    assert str(value["parents_total"]) not in payload["reason"]
    # The document, not just the body, is within the guard the docs promise.
    size = len(json.dumps(payload, separators=(",", ":"), default=str).encode("utf-8"))
    assert size < 65536


def test_task_detail_withholds_the_body_and_then_trims_links_past_the_guard(
    home: Home, tmp_path: Path
) -> None:
    """A capped document can still be too large: the excerpt goes first, then link ids.

    The cap is a count, not a byte bound. Long ids under the cap still overshoot 65,536, so
    the body is withheld (``body_omitted``) and the tail ids are trimmed; the delivered
    document must land at or under the guard without silently re-clipping the excerpt.
    """
    body = "a body that must be withheld, not re-clipped"
    _kanban(home, "alpha", [_task(1)])
    long_id = "x" * 130
    _extend_board(
        home,
        "alpha",
        body=("t1", body),
        links=[("t1", f"{index:04d}{long_id}") for index in range(500)],
    )
    cfg = _kanban_cfg(home, ["alpha"])
    _, payload, _ = _call(cfg, "fleet_task_detail", {"board": "alpha", "task_id": "t1"}, tmp_path)
    value = payload["value"]
    assert payload["state"] == "ok"
    assert payload["code"] == "E_KANBAN_LIMIT_TRUNCATED"
    assert value["body_omitted"] is True
    assert value["task"]["body"] is None
    assert value["task"]["body_omitted"] is True
    assert value["task"]["body_truncated"] is True
    # The length of what was withheld is still reported; the excerpt itself is gone.
    assert value["task"]["body_chars"] == len(body)
    assert value["children_total"] == 500
    assert len(value["children"]) < 500
    assert value["children_dropped"] > 0
    assert "body excerpt was withheld" in payload["reason"]
    size = len(json.dumps(payload, separators=(",", ":"), default=str).encode("utf-8"))
    assert size <= 65536


def test_workers_board_with_no_claim_ledger_is_empty_with_a_reason(
    home: Home, tmp_path: Path
) -> None:
    """Readable and quiet is ``empty`` with a reason, not ``unreachable`` and not silence."""
    _kanban(home, "alpha", [_task(1)])
    cfg = _kanban_cfg(home, ["alpha"])
    is_error, payload, _ = _call(cfg, "fleet_workers", {}, tmp_path)
    assert is_error is False
    assert payload["signal"] == "kanban.workers"
    assert payload["state"] == "empty"
    assert payload["code"] is None
    assert payload["value"]["claims"] == []
    assert payload["value"]["count"] == 0
    assert "task_runs" in payload["reason"]
    assert payload["value"]["boards"][0]["state"] == "empty"
    assert "alive" not in payload["reason"].lower()


def test_workers_lists_open_claims_with_identity_and_no_liveness_verdict(
    home: Home, tmp_path: Path
) -> None:
    _kanban(home, "alpha", [_task(1), _task(2)])
    now = int(time.time())
    _extend_board(
        home,
        "alpha",
        runs=[
            ("t1", "maint-lead", "running", "lock-1", None, None, now - 30, now - 120, None, None),
            (
                "t2",
                "default",
                "completed",
                "lock-2",
                None,
                None,
                now - 60,
                now - 90,
                now - 60,
                "ok",
            ),
        ],
    )
    cfg = _kanban_cfg(home, ["alpha"])
    _, payload, _ = _call(cfg, "fleet_workers", {"board": "alpha"}, tmp_path)
    value = payload["value"]
    assert payload["state"] == "ok"
    assert value["count"] == 1
    row = value["claims"][0]
    assert row["task_id"] == "t1"
    assert row["board"] == "alpha"
    assert row["home"] == str(home.root)
    assert row["profile"] == "maint-lead"
    assert row["host"]["node_id"]
    assert row["claimed_at"] == now - 120
    assert row["claim_age_s"] >= 100
    assert row["heartbeat_age_s"] >= 20
    assert row["liveness"] == "claim_open"
    assert row["liveness_proven"] is False
    assert row["claim_expired"] is None
    assert value["runs_total"] == 2
    assert value["runs_by_status"] == {"completed": 1, "running": 1}
    assert value["last_claim_age_s"] >= 20
    assert "alive" in value["liveness_caveat"]
    assert value["boards"][0]["claim_basis"] == "task_runs.ended_at IS NULL"
    assert value["tier"] == "copy"


def test_workers_profile_filter_is_exact_and_can_empty_the_list(home: Home, tmp_path: Path) -> None:
    _kanban(home, "alpha", [_task(1), _task(2)])
    now = int(time.time())
    _extend_board(
        home,
        "alpha",
        runs=[
            ("t1", "maint-lead", "running", None, None, None, now, now - 10, None, None),
            ("t2", "default", "running", None, None, None, now, now - 10, None, None),
        ],
    )
    cfg = Config.from_mapping(
        {
            "homes": [str(home.root)],
            "boards": {"include": ["alpha"]},
            "sessions": {"allow_profiles": ["maint-lead"]},
        }
    )
    _, one, _ = _call(cfg, "fleet_workers", {"profile": "maint-lead"}, tmp_path)
    assert [row["profile"] for row in one["value"]["claims"]] == ["maint-lead"]

    # QA-001 F1: a filter that names anything outside ``sessions.allow_profiles`` — a
    # hidden profile or a name that never existed — gets the ordinary empty page with the
    # filter echo nulled, so neither the rows nor the prose says whether it was real.
    for unlisted in ("never-used", "default"):
        _, none, _ = _call(cfg, "fleet_workers", {"profile": unlisted}, tmp_path)
        assert none["state"] == "empty"
        assert none["value"]["claims"] == []
        assert none["value"]["filters"]["profile"] is None
        assert unlisted not in json.dumps(none)
        assert "0 open claims" in none["reason"]
        assert "matching profile" not in none["reason"]
        assert none["value"]["boards"][0]["profile_filter"] is None

    _, unfiltered, _ = _call(cfg, "fleet_workers", {}, tmp_path)
    assert "matching profile" not in unfiltered["reason"]


def test_workers_empty_reason_never_names_a_filter_the_board_could_not_apply(
    home: Home, tmp_path: Path
) -> None:
    """A ``task_runs`` without a ``profile`` column cannot filter; the reason must not pretend.

    The filter is silently unapplicable on an old board, so ``profile_filter`` stays ``None``
    and the empty reason omits the clause — claiming a match that never happened would be a
    worse answer than admitting the column is missing.
    """
    path = _kanban(home, "alpha", [_task(1)])
    con = sqlite3.connect(path)
    try:
        con.execute(
            "CREATE TABLE task_runs (id INTEGER PRIMARY KEY, task_id TEXT, status TEXT,"
            " started_at INTEGER, ended_at INTEGER)"
        )
        con.execute(
            "INSERT INTO task_runs (task_id, status, started_at, ended_at) VALUES"
            " ('t1', 'completed', 1700000000, 1700000060)"
        )
        con.commit()
    finally:
        con.close()
    cfg = _kanban_cfg(home, ["alpha"])
    _, payload, _ = _call(cfg, "fleet_workers", {"profile": "never-used"}, tmp_path)
    assert payload["state"] == "empty", payload["reason"]
    assert "matching profile" not in payload["reason"]
    assert "0 open claims" in payload["reason"]


def test_workers_unreadable_board_is_unreachable_not_an_empty_list(
    home: Home, tmp_path: Path
) -> None:
    broken = _board_db(home, "alpha")
    broken.parent.mkdir(parents=True)
    broken.write_bytes(b"not sqlite, again")
    cfg = _kanban_cfg(home, ["alpha"])
    _, payload, _ = _call(cfg, "fleet_workers", {}, tmp_path)
    assert payload["state"] == "unreachable"
    assert payload["code"] == "E_UNAVAILABLE"
    entry = payload["value"]["boards"][0]
    assert entry["state"] == "unreachable"
    assert entry["code"] == "E_UNAVAILABLE"
    assert entry["claims"] == 0
    assert entry["runs_total"] is None
    assert "no open claims" not in payload["reason"]


def test_workers_refuses_outside_boards_with_the_same_wording(home: Home, tmp_path: Path) -> None:
    _kanban(home, "outside", [_task(1)])
    cfg = _kanban_cfg(home, ["alpha"])
    _, workers, _ = _call(cfg, "fleet_workers", {"board": "outside"}, tmp_path)
    _, tasks, _ = _call(cfg, "fleet_tasks", {"board": "outside"}, tmp_path)
    assert workers["code"] == tasks["code"] == "E_FORBIDDEN"
    assert workers["reason"].replace("'outside'", "'X'") == tasks["reason"].replace(
        "'outside'", "'X'"
    )


def test_boards_duplicate_homes_first_home_without_db_is_not_found_and_hides_counts(
    home: Home, tmp_path: Path
) -> None:
    """Documented behaviour: resolution takes the first home, so a later copy is invisible.

    The row says E_NOT_FOUND with null counts and ``duplicate_homes: true`` — it must not
    borrow the second home's database, and it must not look like a quiet board.
    """
    first = home
    second = Home(tmp_path / "second")
    bare = first.root / "kanban" / "boards" / "alpha"
    bare.mkdir(parents=True)
    (bare / "board.json").write_text(json.dumps({"slug": "alpha"}), encoding="utf-8")
    _kanban(second, "alpha", [_task(1), _task(2, status="done")])
    cfg = Config.from_mapping(
        {"homes": [str(first.root), str(second.root)], "boards": {"include": ["alpha"]}}
    )
    _, payload, _ = _call(cfg, "fleet_boards", {}, tmp_path)
    rows = payload["value"]["boards"]
    assert len(rows) == 1
    row = rows[0]
    assert row["home"] == str(first.root)
    assert row["db_present"] is False
    assert row["state"] == "unreachable"
    assert row["code"] == "E_NOT_FOUND"
    assert row["duplicate_homes"] is True
    assert row["task_count"] is None
    assert row["counts_by_status"] is None
    assert row["last_activity_at"] is None
    assert payload["state"] == "unreachable"
    assert payload["code"] == "E_NOT_FOUND"

    # The single-task tools refuse to pick a home at all, exactly as fleet_tasks does.
    for name, args in (
        ("fleet_tasks", {"board": "alpha"}),
        ("fleet_task_detail", {"board": "alpha", "task_id": "t1"}),
        ("fleet_task_comments", {"board": "alpha", "task_id": "t1"}),
        ("fleet_task_events", {"board": "alpha", "task_id": "t1"}),
    ):
        _, ambiguous, _ = _call(cfg, name, args, tmp_path)
        assert ambiguous["code"] == "E_KANBAN_SCOPE_AMBIGUOUS", name

    # fleet_workers is the deliberate exception: a claim belongs to the board copy that
    # recorded it, so both homes are reported (each with its own state) instead of one
    # being hidden behind an ambiguity error. The unreadable copy stays unreadable.
    _, workers, _ = _call(cfg, "fleet_workers", {"board": "alpha"}, tmp_path)
    entries = workers["value"]["boards"]
    assert [entry["home"] for entry in entries] == [str(first.root), str(second.root)]
    assert entries[0]["code"] == "E_NOT_FOUND"
    assert entries[1]["state"] == "empty"
    assert all(entry["duplicate_homes"] is True for entry in entries)
    assert workers["state"] == "unreachable"
    assert workers["code"] == "E_NOT_FOUND"


# --- kanban: fleet_task_comments / fleet_task_events (FM-32a.4.3) -------------------
#
# Same synthetic-home discipline. The fixtures carry genuinely sensitive strings through
# both tools because the privacy contract is the point: bodies are OFF by default, and an
# opted-in excerpt must come back redacted and capped, never raw.

PEM_SECRET = "-----BEGIN RSA PRIVATE KEY-----\n" + "MIIEow" * 40 + "\n-----END RSA PRIVATE KEY-----"
BEARER_SECRET = "Authorization: Bearer abcdef0123456789abcdef0123456789"
GHP_SECRET = "ghp_" + "d" * 36
SENSITIVE_BODY = f"{PEM_SECRET}\n{BEARER_SECRET}\ntoken {GHP_SECRET}"


def test_comments_default_emits_no_body_text_at_all(home: Home, tmp_path: Path) -> None:
    """include_body defaults to false: metadata only, and the wire carries no secret."""
    _kanban(home, "alpha", [_task(1)])
    _child_rows(home, "alpha", comments=[("t1", "alice", SENSITIVE_BODY, 1700000100)])
    cfg = _kanban_cfg(home, ["alpha"])
    _, payload, _ = _call(cfg, "fleet_task_comments", {"board": "alpha", "task_id": "t1"}, tmp_path)
    assert payload["signal"] == "kanban.task_comments"
    assert payload["state"] == "ok"
    value = payload["value"]
    assert value["include_body"] is False
    assert value["count"] == value["total"] == 1
    row = value["comments"][0]
    assert set(row) == {"id", "author", "created_at", "chars", "has_body"}
    assert row["author"] == "alice"
    assert row["has_body"] is True
    assert row["chars"] > 0
    wire = json.dumps(payload, default=str)
    for fragment in ("BEGIN RSA PRIVATE KEY", "Bearer abcdef", GHP_SECRET):
        assert fragment not in wire


def test_comments_include_body_redacts_and_clips_an_opt_in_excerpt(
    home: Home, tmp_path: Path
) -> None:
    _kanban(home, "alpha", [_task(1)])
    _child_rows(
        home, "alpha", comments=[("t1", "alice", SENSITIVE_BODY + "\n" + "y" * 3000, 1700000100)]
    )
    cfg = _kanban_cfg(home, ["alpha"])
    _, payload, _ = _call(
        cfg,
        "fleet_task_comments",
        {"board": "alpha", "task_id": "t1", "include_body": True},
        tmp_path,
    )
    value = payload["value"]
    assert value["include_body"] is True
    assert value["body_budget_chars"] == 2000
    row = value["comments"][0]
    assert "BEGIN RSA PRIVATE KEY" not in row["body"]
    assert "Bearer abcdef" not in row["body"]
    assert GHP_SECRET not in row["body"]
    assert "REDACTED" in row["body"]
    assert row["body_truncated"] is True
    assert len(row["body"]) == 2000
    assert row["chars"] > 3000
    assert GHP_SECRET not in json.dumps(payload, default=str)


def test_comments_empty_task_is_empty_with_a_reason_naming_the_task(
    home: Home, tmp_path: Path
) -> None:
    _kanban(home, "alpha", [_task(1)])
    cfg = _kanban_cfg(home, ["alpha"])
    _, payload, _ = _call(cfg, "fleet_task_comments", {"board": "alpha", "task_id": "t1"}, tmp_path)
    assert payload["state"] == "empty"
    assert payload["code"] is None
    assert "t1" in payload["reason"]
    assert "none" in payload["reason"]
    assert payload["value"]["comments"] == []
    assert payload["value"]["count"] == payload["value"]["total"] == 0


def test_comments_unknown_task_board_policy_and_unreadable_are_distinct(
    home: Home, tmp_path: Path
) -> None:
    _kanban(home, "alpha", [_task(1)])
    _kanban(home, "outside", [_task(1)])
    cfg = _kanban_cfg(home, ["alpha"])
    _, missing, _ = _call(
        cfg, "fleet_task_comments", {"board": "alpha", "task_id": "t_nope"}, tmp_path
    )
    assert missing["state"] == "unreachable"
    assert missing["code"] == "E_NOT_FOUND"
    assert "t_nope" in missing["reason"]
    assert "does not exist" in missing["reason"]

    _, denied, _ = _call(
        cfg, "fleet_task_comments", {"board": "outside", "task_id": "t1"}, tmp_path
    )
    _, detail_denied, _ = _call(
        cfg, "fleet_task_detail", {"board": "outside", "task_id": "t1"}, tmp_path
    )
    assert denied["code"] == "E_FORBIDDEN"
    assert denied["reason"].replace("'outside'", "'X'") == detail_denied["reason"].replace(
        "'outside'", "'X'"
    )
    assert "not allowed by board policy" in denied["reason"]
    assert denied["value"]["comments"] == []

    broken = _board_db(home, "beta")
    broken.parent.mkdir(parents=True)
    broken.write_bytes(b"still not sqlite")
    cfg_beta = _kanban_cfg(home, ["alpha", "beta"])
    _, unreadable, _ = _call(
        cfg_beta, "fleet_task_comments", {"board": "beta", "task_id": "t1"}, tmp_path
    )
    assert unreadable["state"] == "unreachable"
    assert unreadable["code"] == "E_UNAVAILABLE"


def test_comments_newest_first_since_filter_and_limit_page_cursor(
    home: Home, tmp_path: Path
) -> None:
    _kanban(home, "alpha", [_task(1)])
    _child_rows(
        home,
        "alpha",
        comments=[
            ("t1", "alice", "oldest", 1700001000),
            ("t1", "bob", "middle", 1700001010),
            ("t1", "carol", "newest", 1700001020),
        ],
    )
    cfg = _kanban_cfg(home, ["alpha"])
    _, payload, _ = _call(cfg, "fleet_task_comments", {"board": "alpha", "task_id": "t1"}, tmp_path)
    rows = payload["value"]["comments"]
    assert [row["author"] for row in rows] == ["carol", "bob", "alice"]
    assert [row["created_at"] for row in rows] == [1700001020, 1700001010, 1700001000]

    _, filtered, _ = _call(
        cfg,
        "fleet_task_comments",
        {"board": "alpha", "task_id": "t1", "since": 1700001015},
        tmp_path,
    )
    assert [row["created_at"] for row in filtered["value"]["comments"]] == [1700001020]
    assert filtered["value"]["total"] == 1

    _, limited, _ = _call(
        cfg, "fleet_task_comments", {"board": "alpha", "task_id": "t1", "limit": 2}, tmp_path
    )
    assert [row["author"] for row in limited["value"]["comments"]] == ["carol", "bob"]
    assert limited["value"]["total"] == 3
    # A limit is a page boundary, not a silent drop: nothing was withheld, and the third
    # comment is one offset away.
    assert limited["value"]["dropped"] == 0
    assert limited["value"]["truncated"] is False
    assert limited["code"] is None
    assert limited["value"]["has_more"] is True
    assert limited["value"]["next_offset"] == 2

    _, rest, _ = _call(
        cfg,
        "fleet_task_comments",
        {"board": "alpha", "task_id": "t1", "limit": 2, "offset": limited["value"]["next_offset"]},
        tmp_path,
    )
    assert [row["author"] for row in rest["value"]["comments"]] == ["alice"]
    assert rest["value"]["has_more"] is False
    assert rest["value"]["next_offset"] is None
    assert rest["value"]["count"] == 1

    _, bad_limit, _ = _call(
        cfg, "fleet_task_comments", {"board": "alpha", "task_id": "t1", "limit": 0}, tmp_path
    )
    assert bad_limit["code"] == "E_PARSE"

    _, bad_offset, _ = _call(
        cfg, "fleet_task_comments", {"board": "alpha", "task_id": "t1", "offset": -1}, tmp_path
    )
    assert bad_offset["code"] == "E_PARSE"


def test_comments_byte_budget_withholds_bodies_before_dropping_rows(
    home: Home, tmp_path: Path
) -> None:
    _kanban(home, "alpha", [_task(1)])
    comments = [
        ("t1", f"author{index}", f"row {index} " + "z" * 4000, 1700001000 + index)
        for index in range(40)
    ]
    _child_rows(home, "alpha", comments=comments)
    cfg = _kanban_cfg(home, ["alpha"])
    _, payload, _ = _call(
        cfg,
        "fleet_task_comments",
        {"board": "alpha", "task_id": "t1", "include_body": True, "limit": 100},
        tmp_path,
    )
    value = payload["value"]
    assert payload["state"] == "ok"
    assert payload["code"] == "E_KANBAN_LIMIT_TRUNCATED"
    assert value["bodies_withheld"] is True
    assert value["include_body"] is True
    assert value["count"] == value["total"] == 40
    assert value["dropped"] == 0
    assert value["truncated"] is True
    assert all(row["body"] is None and row["body_omitted"] is True for row in value["comments"])
    assert "body excerpts were withheld" in payload["reason"]
    assert "z" * 50 not in json.dumps(payload, default=str)
    size = len(json.dumps(payload, separators=(",", ":"), default=str).encode("utf-8"))
    assert size < 65536


def test_events_reduce_payload_to_redacted_scalars_and_never_the_blob(
    home: Home, tmp_path: Path
) -> None:
    _kanban(home, "alpha", [_task(1)])
    payload_text = json.dumps(
        {
            "status": "done",
            "by": "alice",
            "exit_code": 0,
            "summary": "failed with " + GHP_SECRET,
            "worker_output": "blob " + "q" * 5000,
            "worker_lost": {"reason": "nested"},
            "parents": ["t1"],
        }
    )
    _child_rows(
        home,
        "alpha",
        events=[
            ("t1", "commented", 1700002000, payload_text, 7),
            ("t1", "heartbeat", 1700002010, None, None),
            ("t1", "weird", 1700002020, "not json", None),
        ],
    )
    cfg = _kanban_cfg(home, ["alpha"])
    _, payload, _ = _call(cfg, "fleet_task_events", {"board": "alpha", "task_id": "t1"}, tmp_path)
    assert payload["signal"] == "kanban.task_events"
    assert payload["state"] == "ok"
    rows = payload["value"]["events"]
    assert [row["type"] for row in rows] == ["weird", "heartbeat", "commented"]
    assert [row["id"] for row in rows] == sorted((row["id"] for row in rows), reverse=True)

    odd, beat, rich = rows
    assert odd["payload"] is None
    assert odd["payload_present"] is True
    assert odd["payload_omitted"] == 1
    assert beat["payload"] is None
    assert beat["payload_present"] is False
    assert beat["payload_omitted"] == 0
    assert set(rich["payload"]) == {"status", "by", "exit_code", "summary"}
    assert rich["payload"]["status"] == "done"
    assert rich["payload"]["exit_code"] == 0
    assert rich["actor"] == "alice"
    assert int(rich["run_id"]) == 7
    assert rich["task_id"] == "t1"
    assert rich["payload_omitted"] == 3
    assert rich["payload_truncated"] is False
    wire = json.dumps(payload, default=str)
    assert GHP_SECRET not in wire
    assert "q" * 50 not in wire
    assert "nested" not in wire


def test_events_since_task_scope_empty_board_and_unknown_task(home: Home, tmp_path: Path) -> None:
    _kanban(home, "alpha", [_task(1), _task(2)])
    _child_rows(
        home,
        "alpha",
        events=[
            ("t1", "created", 1700003000, json.dumps({"status": "queued"}), None),
            ("t1", "claimed", 1700003010, json.dumps({"by": "alice"}), None),
            ("t2", "created", 1700003020, json.dumps({"status": "queued"}), None),
        ],
    )
    cfg = _kanban_cfg(home, ["alpha"])
    _, scoped, _ = _call(
        cfg, "fleet_task_events", {"board": "alpha", "task_id": "t1", "since": 1700003005}, tmp_path
    )
    assert [row["type"] for row in scoped["value"]["events"]] == ["claimed"]
    assert scoped["value"]["total"] == 1

    _, whole, _ = _call(cfg, "fleet_task_events", {"board": "alpha"}, tmp_path)
    assert [row["type"] for row in whole["value"]["events"]] == ["created", "claimed", "created"]
    assert whole["value"]["total"] == 3

    _kanban(home, "beta", [_task(3)])
    cfg_beta = _kanban_cfg(home, ["alpha", "beta"])
    _, empty, _ = _call(cfg_beta, "fleet_task_events", {"board": "beta"}, tmp_path)
    assert empty["state"] == "empty"
    assert empty["code"] is None
    assert "records no events" in empty["reason"]

    _, missing, _ = _call(
        cfg, "fleet_task_events", {"board": "alpha", "task_id": "t_nope"}, tmp_path
    )
    assert missing["code"] == "E_NOT_FOUND"
    assert "does not exist" in missing["reason"]


def test_comments_and_events_read_the_private_copy_and_never_touch_the_board(
    home: Home, tmp_path: Path
) -> None:
    """A crashed-writer ``-wal`` board: copy tier, no ``-shm``, directory hash unchanged."""
    path = _wal_kanban(
        home,
        "alpha",
        [_task(1)],
        comments=[("t1", "alice", "private body", 1700004000)],
        events=[("t1", "created", 1700004000, json.dumps({"status": "queued"}), None)],
    )
    board_dir = path.parent
    before = _dir_digest(board_dir)
    names = sorted(entry.name for entry in board_dir.iterdir())
    cfg = _kanban_cfg(home, ["alpha"])

    _, comments, _ = _call(
        cfg, "fleet_task_comments", {"board": "alpha", "task_id": "t1"}, tmp_path
    )
    _, events, _ = _call(cfg, "fleet_task_events", {"board": "alpha", "task_id": "t1"}, tmp_path)
    assert comments["value"]["tier"] == events["value"]["tier"] == "copy"
    assert comments["value"]["count"] == events["value"]["count"] == 1
    assert not (board_dir / "kanban.db-shm").exists()
    assert sorted(entry.name for entry in board_dir.iterdir()) == names
    assert _dir_digest(board_dir) == before


# ---------------------------------------------------------------------------
# full-history pagination (PR #25 rework, FM-32a.4.3)
# ---------------------------------------------------------------------------

_CHILD_BUDGET_BYTES = 65_536
_WALK_STEP_LIMIT = 500


def _doc_size(payload: dict[str, Any]) -> int:
    """Same measurement the tool's byte guard uses, applied to what the caller received."""
    return len(json.dumps(payload, separators=(",", ":"), default=str).encode("utf-8"))


def _walk(tool: str, cfg: Config, params: dict[str, Any], tmp_path: Path) -> list[dict[str, Any]]:
    """Follow ``next_offset`` until the terminal page; assert the contract at every step."""
    pages: list[dict[str, Any]] = []
    offset = 0
    for _step in range(200):
        _, payload, _ = _call(cfg, tool, {**params, "offset": offset}, tmp_path)
        assert payload["state"] == "ok", payload
        value = payload["value"]
        assert value["offset"] == offset
        assert _doc_size(payload) <= _CHILD_BUDGET_BYTES
        rows = value["events" if tool == "fleet_task_events" else "comments"]
        assert value["count"] == len(rows)
        # A page normally carries rows; the one exception is a page whose only remaining
        # row is itself oversized, which is skipped rather than repeated forever.
        assert value["count"] >= 1 or value["oversized_skipped"] >= 1
        pages.append(payload)
        if not value["has_more"]:
            # Terminal page: no continuation cursor, nothing withheld from the page.
            assert value["next_offset"] is None
            assert value["dropped"] == 0
            if not value.get("bodies_withheld") and not value["oversized_skipped"]:
                assert payload["code"] is None
            return pages
        # A mid-walk page must hand back a cursor that resumes exactly after everything it
        # consumed — the rows it delivered plus any oversized row it skipped. Never the
        # same offset, so a ``while has_more`` walk always terminates.
        assert value["next_offset"] == offset + value["count"] + value["oversized_skipped"]
        assert value["next_offset"] > offset
        offset = value["next_offset"]
    raise AssertionError(f"{tool} pagination never terminated")


def _event_fixture(
    total: int, *, task: str = "t1", long_payload: bool = False
) -> list[tuple[Any, ...]]:
    """``total`` events, ids in insertion order, created_at strictly increasing."""
    events: list[tuple[Any, ...]] = []
    for index in range(total):
        payload = {"status": "running", "actor": f"worker-{index % 7}", "attempt": index}
        if long_payload:
            payload["worker_output"] = "o" * 4000
        events.append(
            (
                task,
                "commented" if index % 3 else "heartbeat",
                1_700_000_000 + index,
                json.dumps(payload),
                index % 5,
            )
        )
    return events


def test_events_full_walk_reaches_all_1201_rows_exactly_once(home: Home, tmp_path: Path) -> None:
    """The review's probe: 1,201 events at limit=500 must be fully reachable, not 253/948."""
    _kanban(home, "alpha", [_task(1)])
    _child_rows(home, "alpha", events=_event_fixture(1201))
    cfg = _kanban_cfg(home, ["alpha"])

    _, first, _ = _call(
        cfg,
        "fleet_task_events",
        {"board": "alpha", "task_id": "t1", "limit": _WALK_STEP_LIMIT},
        tmp_path,
    )
    assert first["value"]["total"] == 1201
    assert first["value"]["has_more"] is True
    assert first["value"]["next_offset"] == first["value"]["count"]
    # The byte guard, not the limit, decides the page: it must say so instead of losing rows.
    if first["value"]["count"] < _WALK_STEP_LIMIT:
        assert first["code"] == "E_KANBAN_LIMIT_TRUNCATED"
        assert "next_offset" in first["reason"]

    pages = _walk(
        "fleet_task_events",
        cfg,
        {"board": "alpha", "task_id": "t1", "limit": _WALK_STEP_LIMIT},
        tmp_path,
    )
    assert len(pages) > 1
    seen: list[tuple[int, int]] = []
    for page in pages:
        assert page["value"]["total"] == 1201
        assert page["value"]["truncated"] is (page["value"]["dropped"] > 0)
        seen.extend((row["created_at"], row["id"]) for row in page["value"]["events"])
    assert [row_id for _created, row_id in seen].__len__() == 1201
    assert len({row_id for _created, row_id in seen}) == 1201  # every id once
    assert {row_id for _created, row_id in seen} == set(range(1, 1202))
    assert seen == sorted(seen, reverse=True)  # created_at DESC, id DESC, across pages
    assert pages[-1]["value"]["next_offset"] is None
    assert pages[-1]["value"]["has_more"] is False
    assert pages[-1]["code"] is None


def test_events_issue_7_shape_walk_completes(home: Home, tmp_path: Path) -> None:
    """The 517-event board shape that used to deliver 305 rows and drop 212."""
    _kanban(home, "alpha", [_task(7)])
    _child_rows(home, "alpha", events=_event_fixture(517, task="t7"))
    cfg = _kanban_cfg(home, ["alpha"])
    pages = _walk(
        "fleet_task_events",
        cfg,
        {"board": "alpha", "task_id": "t7", "limit": _WALK_STEP_LIMIT},
        tmp_path,
    )
    ids = [row["id"] for page in pages for row in page["value"]["events"]]
    assert len(ids) == 517
    assert sorted(ids) == list(range(1, 518))


def test_comments_600_row_walk_completes_without_bodies(home: Home, tmp_path: Path) -> None:
    _kanban(home, "alpha", [_task(1)])
    comments = [
        ("t1", f"author{index % 4}", f"comment {index} " + "c" * 200, 1_700_000_000 + index)
        for index in range(600)
    ]
    _child_rows(home, "alpha", comments=comments)
    cfg = _kanban_cfg(home, ["alpha"])
    pages = _walk(
        "fleet_task_comments",
        cfg,
        {"board": "alpha", "task_id": "t1", "limit": _WALK_STEP_LIMIT, "include_body": False},
        tmp_path,
    )
    rows = [row for page in pages for row in page["value"]["comments"]]
    assert len(rows) == 600
    assert len({row["id"] for row in rows}) == 600
    assert all("body" not in row for row in rows)  # bodies stay off on every page
    assert all(page["value"]["bodies_withheld"] is False for page in pages)
    assert [(row["created_at"]) for row in rows] == sorted(
        (row["created_at"] for row in rows), reverse=True
    )
    assert pages[-1]["value"]["has_more"] is False


def test_comments_include_body_walk_withholds_bodies_but_keeps_paging(
    home: Home, tmp_path: Path
) -> None:
    """Per-page body budget: a page that cannot fit its bodies drops them, never the paging."""
    _kanban(home, "alpha", [_task(1)])
    comments = [
        ("t1", f"author{index % 4}", f"row {index} " + "z" * 4000, 1_700_000_000 + index)
        for index in range(600)
    ]
    _child_rows(home, "alpha", comments=comments)
    cfg = _kanban_cfg(home, ["alpha"])

    pages = _walk(
        "fleet_task_comments",
        cfg,
        {"board": "alpha", "task_id": "t1", "limit": 100, "include_body": True},
        tmp_path,
    )
    assert len(pages) > 1
    for page in pages:
        # 100 x 4,000-char bodies would blow the 65,536-byte guard: bodies are withheld,
        # the metadata still pages, and the withheld bodies are announced with a code on
        # every page — including the terminal one, where the paging flags still close out.
        assert page["value"]["bodies_withheld"] is True
        assert page["code"] == "E_KANBAN_LIMIT_TRUNCATED"
        assert "body excerpts were withheld" in page["reason"]
        assert all(
            row["body"] is None and row["body_omitted"] is True for row in page["value"]["comments"]
        )
        assert all(row["has_body"] is True for row in page["value"]["comments"])
        assert all(row["chars"] > 0 for row in page["value"]["comments"])
    rows = [row for page in pages for row in page["value"]["comments"]]
    assert len({row["id"] for row in rows}) == 600

    # The budget is per page, not per history: a small enough page does carry bodies.
    _, small, _ = _call(
        cfg,
        "fleet_task_comments",
        {"board": "alpha", "task_id": "t1", "limit": 10, "include_body": True},
        tmp_path,
    )
    assert small["value"]["bodies_withheld"] is False
    assert all(row["body"] for row in small["value"]["comments"])
    assert small["value"]["has_more"] is True


def test_comments_walk_terminates_past_a_single_oversized_row(home: Home, tmp_path: Path) -> None:
    """A row that alone busts the guard is skipped-and-counted, never a count:0 page that
    repeats its own offset — a naive ``while has_more`` walk must still reach every id once.

    Bodies are capped to 2,000 chars before delivery, so the oversized row here is one whose
    *author* is 70 KB: any single row whose delivered JSON exceeds 65,536 bytes takes this
    path (comments or events), and the guard must advance past it instead of stalling.
    """
    _kanban(home, "alpha", [_task(1)])
    fat = "f" * 70_000
    comments = [
        ("t1", fat if index == 5 else f"author{index}", f"comment {index}", 1_700_000_000 + index)
        for index in range(12)
    ]
    _child_rows(home, "alpha", comments=comments)
    cfg = _kanban_cfg(home, ["alpha"])

    pages = _walk(
        "fleet_task_comments",
        cfg,
        {"board": "alpha", "task_id": "t1", "limit": 5, "include_body": False},
        tmp_path,
    )

    delivered = [row["id"] for page in pages for row in page["value"]["comments"]]
    skipped = [item for page in pages for item in page["value"]["skipped"]]
    # Union of delivered and skipped ids is the whole history: nothing silently lost.
    assert len(delivered) + len(skipped) == 12
    assert set(delivered) | {item["id"] for item in skipped} == set(range(1, 13))
    assert [item["id"] for item in skipped] == [6]  # the 70 KB row, index 5 -> id 6
    assert skipped[0]["created_at"] == 1_700_000_005
    # Order survives the skip: created_at DESC, id DESC across the delivered rows.
    assert delivered == [row for row in range(12, 0, -1) if row != 6]

    skip_pages = [page for page in pages if page["value"]["oversized_skipped"]]
    assert len(skip_pages) == 1
    skipped_page = skip_pages[0]
    assert skipped_page["value"]["offset"] == 6
    assert skipped_page["value"]["count"] == 0
    assert skipped_page["value"]["oversized_skipped"] == 1
    assert skipped_page["value"]["dropped"] == 4  # withheld, and reachable at next_offset
    assert skipped_page["value"]["next_offset"] == 7  # advanced exactly one past the skip
    assert skipped_page["value"]["has_more"] is True
    assert skipped_page["value"]["truncated"] is True
    assert skipped_page["code"] == "E_KANBAN_LIMIT_TRUNCATED"
    assert "skipped at this offset" in skipped_page["reason"]
    assert "id 6" in skipped_page["reason"]
    assert all(
        page["value"]["oversized_skipped"] == 0 for page in pages if page is not skip_pages[0]
    )


def test_events_walk_terminates_past_a_single_oversized_row(home: Home, tmp_path: Path) -> None:
    """The event guard takes the same skip path: an over-guard row never stalls the walk."""
    _kanban(home, "alpha", [_task(1)])
    fat_kind = "k" * 70_000
    events = [
        (
            "t1",
            fat_kind if index == 4 else f"event-{index}",
            1_700_000_000 + index,
            json.dumps({"status": "running"}),
            None,
        )
        for index in range(9)
    ]
    _child_rows(home, "alpha", events=events)
    cfg = _kanban_cfg(home, ["alpha"])

    pages = _walk(
        "fleet_task_events",
        cfg,
        {"board": "alpha", "task_id": "t1", "limit": 4},
        tmp_path,
    )
    delivered = [row["id"] for page in pages for row in page["value"]["events"]]
    skipped = [item for page in pages for item in page["value"]["skipped"]]
    assert len(delivered) + len(skipped) == 9
    assert set(delivered) | {item["id"] for item in skipped} == set(range(1, 10))
    assert [item["id"] for item in skipped] == [5]  # index 4 -> id 5
    assert skipped[0]["type"] == fat_kind[:64] + "…"
    skip_page = next(page for page in pages if page["value"]["oversized_skipped"])
    assert skip_page["value"]["count"] == 0
    assert skip_page["value"]["next_offset"] == skip_page["value"]["offset"] + 1
    assert skip_page["code"] == "E_KANBAN_LIMIT_TRUNCATED"
    assert "skipped at this offset" in skip_page["reason"]
    assert "id 5" in skip_page["reason"]


def test_child_order_is_created_at_desc_then_id_desc_for_backfilled_rows(
    home: Home, tmp_path: Path
) -> None:
    """docs/kanban.md promises created_at DESC, id DESC — rows written out of order prove it."""
    _kanban(home, "alpha", [_task(1)])
    stamps = [1_700_000_500, 1_700_000_100, 1_700_000_900, 1_700_000_100, 1_700_000_700]
    comments = [
        ("t1", f"author{index}", f"backfill {index}", stamp) for index, stamp in enumerate(stamps)
    ]
    _child_rows(home, "alpha", comments=comments)
    cfg = _kanban_cfg(home, ["alpha"])

    _, payload, _ = _call(cfg, "fleet_task_comments", {"board": "alpha", "task_id": "t1"}, tmp_path)
    rows = payload["value"]["comments"]
    # created_at DESC with id DESC breaking the 1_700_000_100 tie (ids 2 and 4).
    assert [(row["created_at"], row["id"]) for row in rows] == [
        (1_700_000_900, 3),
        (1_700_000_700, 5),
        (1_700_000_500, 1),
        (1_700_000_100, 4),
        (1_700_000_100, 2),
    ]

    # Same rows, walked two at a time: the concatenation must equal the single-page order.
    walked: list[int] = []
    offset = 0
    for _step in range(10):
        _, page, _ = _call(
            cfg,
            "fleet_task_comments",
            {"board": "alpha", "task_id": "t1", "limit": 2, "offset": offset},
            tmp_path,
        )
        walked.extend(row["id"] for row in page["value"]["comments"])
        if not page["value"]["has_more"]:
            break
        offset = page["value"]["next_offset"]
    assert walked == [3, 5, 1, 4, 2]

    # Events follow the same documented order.
    _child_rows(
        home,
        "alpha",
        events=[
            ("t1", "created", 1_700_000_050, json.dumps({"status": "queued"}), None),
            ("t1", "claimed", 1_700_000_010, json.dumps({"by": "alice"}), None),
            ("t1", "heartbeat", 1_700_000_080, None, None),
        ],
    )
    _, events, _ = _call(cfg, "fleet_task_events", {"board": "alpha", "task_id": "t1"}, tmp_path)
    assert [row["created_at"] for row in events["value"]["events"]] == [
        1_700_000_080,
        1_700_000_050,
        1_700_000_010,
    ]


def test_events_payload_actor_is_an_allowlisted_hint(home: Home, tmp_path: Path) -> None:
    """payload.actor is documented as the first actor hint, so the allowlist must carry it."""
    _kanban(home, "alpha", [_task(1)])
    _child_rows(
        home,
        "alpha",
        events=[
            (
                "t1",
                "claimed",
                1_700_001_000,
                json.dumps({"actor": "dana", "status": "running", "note": "x" * 5000}),
                None,
            )
        ],
    )
    cfg = _kanban_cfg(home, ["alpha"])
    _, payload, _ = _call(cfg, "fleet_task_events", {"board": "alpha", "task_id": "t1"}, tmp_path)
    row = payload["value"]["events"][0]
    assert row["actor"] == "dana"
    assert row["payload"]["actor"] == "dana"
    assert row["payload"]["status"] == "running"
    assert "note" not in row["payload"]
    assert row["payload_omitted"] == 1  # ``note`` withheld, ``actor`` no longer counts


# --- M5c Hub query wiring (default off, injected provider) ---------------------------


def test_hub_query_route_is_default_off_and_inventory_unchanged(
    cfg: Config, tmp_path: Path
) -> None:
    server = server_mod.build_server(cfg, tmp_root=tmp_path / "scratch")
    assert len(TOOL_NAMES) == 18
    assert server_mod.descriptor_drift(server) == []
    assert server_mod.signature_drift(server) == []
    is_error, payload, _ = _run(
        server, "fleet_sessions", {"profile": "alpha", "node_key": "a" * 32}
    )
    assert is_error is False
    assert payload["state"] == "unknown"
    assert payload["code"] == "E_FEDERATION_DISABLED"
    assert payload["value"] is None
    assert payload["node_key"] == "a" * 32
    assert "sessions" not in payload["value"] if isinstance(payload.get("value"), dict) else True


def test_hub_query_explicit_null_node_key_keeps_local_path(cfg: Config, tmp_path: Path) -> None:
    """An explicit ``{"node_key": null}`` is omitted: local read, provider untouched."""
    calls: list[tuple[str, str, dict[str, Any]]] = []

    class FakeProvider:
        def query(self, tool: str, node_key: str, args: dict[str, Any]) -> dict[str, Any]:
            calls.append((tool, node_key, args))
            raise AssertionError("provider must not be called when node_key is null")

    args_by_tool: dict[str, dict[str, Any]] = {
        "fleet_task_detail": {"board": "alpha", "task_id": "t1"},
        "fleet_task_comments": {"board": "alpha", "task_id": "t1"},
        "fleet_task_events": {"board": "alpha", "task_id": "t1"},
        "fleet_sessions": {"profile": "alpha"},
        "fleet_session_messages": {"profile": "alpha", "session": "s1"},
        "fleet_session_search": {"profile": "alpha", "query": "hello"},
        "fleet_session_relations": {"profile": "alpha", "session": "s2"},
        "fleet_boards": {},
        "fleet_tasks": {"board": "alpha"},
        "fleet_agents": {},
        "fleet_workers": {},
    }
    assert set(args_by_tool) == set(NODE_KEY_TOOLS)
    server = server_mod.build_server(cfg, tmp_root=tmp_path / "scratch", hub_query=FakeProvider())
    for name, base_args in args_by_tool.items():
        is_error, omitted, _ = _run(server, name, dict(base_args))
        assert is_error is False, name
        assert omitted.get("code") != "E_FEDERATION_DISABLED", name
        is_error, explicit_null, _ = _run(server, name, {**base_args, "node_key": None})
        assert is_error is False, name
        assert explicit_null.get("code") != "E_FEDERATION_DISABLED", name
        assert {k: v for k, v in explicit_null.items() if k != "read_at"} == {
            k: v for k, v in omitted.items() if k != "read_at"
        }, name
    assert calls == []


def test_hub_query_routes_through_injected_provider_and_redacts(
    cfg: Config, tmp_path: Path
) -> None:
    calls: list[tuple[str, str, dict[str, Any]]] = []

    class FakeProvider:
        def query(self, tool: str, node_key: str, args: dict[str, Any]) -> dict[str, Any]:
            calls.append((tool, node_key, args))
            return {
                "schema_version": 1,
                "signal": "sessions.list",
                "value": {
                    "node_key": node_key,
                    "sessions": [],
                    "has_more": True,
                    "next_cursor": "fwq1.token",
                    "leak": ALPHA_SECRET,
                },
                "state": "ok",
                "code": None,
                "reason": "ok",
                "source": f"hub/{node_key}",
                "read_at": 1,
                "node_key": node_key,
                "via": "hub",
            }

    provider = FakeProvider()
    server = server_mod.build_server(cfg, tmp_root=tmp_path / "scratch", hub_query=provider)
    is_error, payload, text = _run(
        server,
        "fleet_sessions",
        {"profile": "alpha", "node_key": "a" * 32, "cursor": "fwq1.prev", "limit": 3},
    )
    assert is_error is False
    assert payload["state"] == "ok"
    assert payload["node_key"] == "a" * 32
    assert payload["source"] == f"hub/{'a' * 32}"
    assert calls and calls[0][0] == "fleet_sessions"
    assert calls[0][1] == "a" * 32
    assert calls[0][2]["cursor"] == "fwq1.prev"
    assert ALPHA_SECRET not in text
    assert "REDACTED" in text
    # Task detail routes too, with the existing tool name unchanged.
    is_error, payload, _ = _run(
        server,
        "fleet_task_comments",
        {"board": "alpha", "task_id": "t1", "node_key": "a" * 32, "cursor": "fwq1.c"},
    )
    assert is_error is False
    assert calls[-1][0] == "fleet_task_comments"
    assert calls[-1][2]["cursor"] == "fwq1.c"
    # Without node_key the local path is used and the provider is not called.
    before = len(calls)
    is_error, payload, _ = _run(server, "fleet_sessions", {"profile": "alpha"})
    assert is_error is False
    assert payload["signal"] == "sessions.list"
    assert len(calls) == before
