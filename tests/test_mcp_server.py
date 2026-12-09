"""MCP server surface (DESIGN §6.2, §6.3): tools, envelopes, redaction, transports, auth.

These tests need the optional ``mcp`` extra, so CI runs them in the dedicated MCP job
(``uv sync --extra dev --extra mcp``) and the base matrix ignores this file — the base
install must keep working with no SDK present (see
``tests/test_smoke.py::test_mcp_console_script_fails_actionably_without_the_extra``).

Transport is the SDK's in-memory client/server pair
(``mcp.shared.memory.create_connected_server_and_client_session``): a real MCP handshake and
real ``call_tool`` round-trip over memory streams, no sockets, no subprocess.
"""

from __future__ import annotations

import asyncio
import json
import sys
import types
from pathlib import Path
from typing import Any

import pytest
from mcp.shared.memory import create_connected_server_and_client_session

from hermes_fleetwatch.core.config import Config
from hermes_fleetwatch.mcp_server import server as server_mod
from hermes_fleetwatch.mcp_server.auth import (
    BearerAuthMiddleware,
    HttpAuthError,
    is_loopback,
    resolve_http_auth,
)
from hermes_fleetwatch.mcp_server.tools import TOOL_NAMES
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
            payload = json.loads(text) if text else {}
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


def test_advertises_exactly_the_seven_tools(cfg: Config) -> None:
    assert [tool.name for tool in _list_tools(cfg)] == list(TOOL_NAMES)


def test_every_tool_has_a_published_schema_file() -> None:
    published = {path.stem for path in SCHEMA_DIR.glob("*.json")}
    assert set(TOOL_NAMES) <= published
    for name in TOOL_NAMES:
        assert (SCHEMA_DIR / f"{name}.json").is_file(), name


def test_mcp_arguments_match_the_published_input_schema(cfg: Config) -> None:
    """The SDK-generated argument schema and ``schema/<tool>.json`` must not drift.

    Compared: property names (MCP ⊆ published — a binding may expose a narrower surface than
    the documented contract), required names (exact) and every enum (exact).
    """
    for tool in _list_tools(cfg):
        published = json.loads((SCHEMA_DIR / f"{tool.name}.json").read_text(encoding="utf-8"))
        doc = published["inputSchema"]
        assert set(tool.inputSchema.get("properties", {})) <= set(doc["properties"]), tool.name
        assert set(tool.inputSchema.get("required", [])) == set(doc["required"]), tool.name
        for param, spec in tool.inputSchema.get("properties", {}).items():
            documented = doc["properties"][param]
            if not isinstance(documented, dict) or "enum" not in documented:
                continue
            # Optional parameters arrive as ``anyOf: [{enum: ...}, {type: null}]``.
            advertised = spec.get("enum")
            if advertised is None:
                advertised = next(
                    (part.get("enum") for part in spec.get("anyOf", []) if part.get("enum")),
                    None,
                )
            assert advertised == documented["enum"], (tool.name, param)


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


def test_denied_profile_is_an_e_fobidden_result(cfg: Config, tmp_path: Path) -> None:
    is_error, payload, _ = _call(cfg, "fleet_sessions", {"profile": "ghost"}, tmp_path)
    assert is_error is False, "a policy denial must not become a protocol error"
    assert payload["code"] == "E_FORBIDDEN"
    assert payload["state"] == "unreachable"
    assert payload["value"] is None
    assert payload["source"] == ""


def test_denied_and_unknown_profile_are_indistinguishable(cfg: Config, tmp_path: Path) -> None:
    denied = _call(cfg, "fleet_sessions", {"profile": "ghost"}, tmp_path)[1]
    absent = _call(cfg, "fleet_sessions", {"profile": "beta"}, tmp_path)[1]
    assert denied == absent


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
    """``--check`` must fail on a listener that serving would refuse, and print the plan."""
    monkeypatch.setenv("HERMES_FLEETWATCH_TOKEN", "s3cret")
    base = ["--check", "--homes", str(home.root), "--transport", "streamable-http"]

    assert server_mod.main([*base, "--host", "0.0.0.0"]) == 4
    assert "i-know-this-is-public" in capsys.readouterr().err

    assert server_mod.main([*base, "--host", "0.0.0.0", "--i-know-this-is-public"]) == 0
    plan = json.loads(capsys.readouterr().out)["http"]
    assert plan == {"host": "0.0.0.0", "port": 8765, "auth": "HERMES_FLEETWATCH_TOKEN"}

    monkeypatch.delenv("HERMES_FLEETWATCH_TOKEN")
    assert server_mod.main([*base, "--insecure"]) == 0
    assert json.loads(capsys.readouterr().out)["http"]["auth"] == "none"
    assert server_mod.main([*base, "--insecure", "--host", "0.0.0.0"]) == 4
    assert "without a bearer token" in capsys.readouterr().err

    # stdio needs no listener policy at all
    assert server_mod.main(["--check", "--homes", str(home.root), "--transport", "stdio"]) == 0
    assert "http" not in json.loads(capsys.readouterr().out)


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
