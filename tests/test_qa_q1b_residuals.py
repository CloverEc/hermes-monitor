"""Q1b residuals: evidence paths, comment stats, heartbeat rows and shared-log ids.

Each channel here was *reproduced* before it was closed (``cache/scratch/q1b-repro``):
a hidden profile's workspace path reached ``fleet_findings`` evidence verbatim, a
NULL-profile heartbeat row spelled it in ``backend_id``, a comment authored by it
published its exact length and ``has_body=true``, a body about it was emitted under
``include_body``, and bare session/goal ids in shared log samples survived.

The fixes are tightening-only.  Nothing in this module asserts a *new* permission; it
pins that a denied subject is indistinguishable from an absent one on every changed
surface, and that the documented residuals (free board prose, host byte totals) stay
documented rather than silently widening.
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any

import pytest

#: The transport sweeps need the ``[mcp]`` extra (``httpx`` + ``mcp``).  The base
#: dependency matrix installs only ``[dev]`` and must still collect this file cleanly,
#: exactly like ``test_mcp_server.py`` / ``test_profile_scope_qa001.py`` are excluded
#: from it; without the extra the module skips and the core gate keeps its own module.
pytest.importorskip("httpx", reason="Q1b sweeps drive the HTTP transport")
pytest.importorskip("mcp", reason="Q1b sweeps drive the MCP server")

import httpx
from mcp import ClientSession
from mcp.client import streamable_http as streamable_http_mod
from mcp.client.stdio import StdioServerParameters, stdio_client

from hermes_fleetwatch.core import logs as logs_mod
from hermes_fleetwatch.core.config import Config
from hermes_fleetwatch.core.profile_scope import ProfileGate
from hermes_fleetwatch.mcp_server import server as server_mod
from hermes_fleetwatch.mcp_server.tools import _BoundaryRedactor
from tests.qa_scope_fixtures import (
    ALPHA,
    LIVE,
    MISSING,
    NX,
    SHARED_IDS,
    all_sentinels,
    build_qa_home,
    q1b_home,
    qa_config,
    qa_mapping,
    write_qa_config,
)
from tests.test_profile_scope_qa001 import (
    BUDGET_BYTES,
    TOOL_CALLS,
    WORKTREE,
    _assert_quiet,
    _call,
    _doc_size,
)

#: The documented replacement token; pinned against ``logs.SCRUBBED_ID`` in the grammar test.
SCRUBBED_ID = "<id:scrubbed>"


def _scrub_shared_ids(text: str, *, enabled: bool) -> str:
    """Late-bound so a pre-fix tree fails at the call site, not at import time."""
    return logs_mod._scrub_shared_ids(text, enabled=enabled)  # type: ignore[attr-defined]


def collect_logs(*args: Any, **kwargs: Any) -> dict[str, Any]:
    return logs_mod.collect_logs(*args, **kwargs)


#: Bytes the comments document must stay under for every page (DESIGN §6.4).
COMMENTS_BUDGET_BYTES = 65_536


@pytest.fixture()
def home(tmp_path: Path) -> Path:
    return q1b_home(tmp_path)


@pytest.fixture()
def cfg(home: Path) -> Config:
    return qa_config(home)


# --- C4: evidence paths ---------------------------------------------------------------


def test_scrub_paths_rewrites_only_denied_segments() -> None:
    """The single helper: shape-preserving, casefold, never touching allowed/absent names."""
    gate = ProfileGate(frozenset({LIVE}))
    denied = frozenset({NX})

    assert (
        gate.scrub_paths(f"/home/u/.hermes/profiles/{NX}/workspace/repo", denied)
        == "/home/u/.hermes/profiles/<redacted>/workspace/repo"
    )
    # Casefold: the same segment spelled in another case is the same profile.
    assert (
        gate.scrub_paths(f"/h/profiles/{NX.upper()}/workspace", denied)
        == "/h/profiles/<redacted>/workspace"
    )
    # Allowed and never-seen names are left verbatim; a sentence stays a sentence.
    assert gate.scrub_paths(f"/h/profiles/{LIVE}/x", denied) == f"/h/profiles/{LIVE}/x"
    assert gate.scrub_paths(f"/h/profiles/{MISSING}/x", denied) == f"/h/profiles/{MISSING}/x"
    assert gate.scrub_paths(f"see profiles/{NX}/logs now", denied) == (
        "see profiles/<redacted>/logs now"
    )
    # A bare name that is not a path segment is content, not a location.
    assert gate.scrub_paths(f"{NX} is mentioned", denied) == f"{NX} is mentioned"


def test_scrub_paths_handles_every_json_terminator() -> None:
    """A path can end at a quote, comma, sentence period, EOL or before ``/sub``.

    The old ``(?=/|$)`` lookahead only saw a slash or end-of-string, so a path serialised
    into JSON (``"…/profiles/qa-profile-nx"``) or prose (``…/qa-profile-nx.``) leaked the
    bare last segment.  A longer name that merely *starts* with the denied one must not be
    rewritten (prefix safety).
    """
    gate = ProfileGate(frozenset({LIVE}))
    denied = frozenset({NX})
    redacted = "/srv/profiles/<redacted>"
    # JSON string values end at the closing quote, or a comma before the next field.
    assert gate.scrub_paths(f'{{"path": "/srv/profiles/{NX}"}}', denied) == (
        f'{{"path": "{redacted}"}}'
    )
    assert gate.scrub_paths(f"[/srv/profiles/{NX}, x]", denied) == f"[{redacted}, x]"
    # Sentence punctuation directly after the segment.
    assert gate.scrub_paths(f"see /srv/profiles/{NX}.", denied) == (f"see {redacted}.")
    # End of string exactly.
    assert gate.scrub_paths(f"/srv/profiles/{NX}", denied) == redacted
    # A real sub-path still scrubs just the segment, tail preserved.
    assert gate.scrub_paths(f"/srv/profiles/{NX}/sub/file", denied) == (f"{redacted}/sub/file")
    # Prefix safety: ``qa-profile-nxyz`` is a different (allowed-shaped) name, not NX.
    assert (
        gate.scrub_paths(f"/srv/profiles/{NX}yz/workspace", denied)
        == f"/srv/profiles/{NX}yz/workspace"
    )


def test_boundary_redactor_scrubs_denied_paths_in_any_payload() -> None:
    """Every emitted string flows through one helper at the tool boundary."""
    redact = _BoundaryRedactor(denied=[NX])
    payload = {
        "evidence": [f"workspace at /h/profiles/{NX}/workspace/repo"],
        "nested": {"reason": f"profiles/{NX}/workspace missing", "n": 1},
        "keep": f"/h/profiles/{LIVE}/workspace",
    }
    text = json.dumps(redact(payload))
    assert NX not in text
    assert text.count("profiles/<redacted>/") == 2
    assert f"/h/profiles/{LIVE}/workspace" in text


def test_session_tools_scrub_a_denied_path_in_allowed_content(cfg: Config, tmp_path: Path) -> None:
    """F-1: session-shaped payloads go through the C4 redactor like every other tool.

    The allowed profile's own session title, message and a board task title carry the
    literal ``/srv/h1/profiles/qa-profile-nx/workspace/repo``.  ``fleet_sessions``,
    ``fleet_session_messages``, ``fleet_session_search`` and ``fleet_session_relations``
    previously returned it verbatim (the builders handed back ``api.*()`` untouched); each
    must now emit ``profiles/<redacted>/`` and keep the allowed content intact.
    """
    calls = {
        "fleet_sessions": {"profile": LIVE},
        "fleet_session_messages": {"profile": LIVE, "session": "qaS1"},
        "fleet_session_search": {"profile": LIVE, "query": "QA001"},
        "fleet_session_relations": {"profile": LIVE, "session": "qaS1"},
    }
    denied_path = f"/srv/h1/profiles/{NX}/workspace/repo"
    for name, arguments in calls.items():
        is_error, payload, text = _call(cfg, name, arguments, tmp_path)
        assert is_error is False, name
        # The raw token may appear only as the placeholder the boundary writes.
        assert NX not in text, f"{name}: denied profile name leaked verbatim"
        assert denied_path not in text, f"{name}: denied path leaked verbatim"
        assert "profiles/<redacted>/workspace/repo" in text, (
            f"{name}: the redactor never ran over this payload"
        )
        # Positive control: the allowed sentinel is still there.
        assert "QA001-SENTINEL-LIVE" in text, name
        _assert_quiet(text, where=f"F-1:{name}")


def test_findings_evidence_never_carries_a_denied_workspace_path(
    cfg: Config, tmp_path: Path
) -> None:
    """The planted ``task_workspaces`` row is exactly the repro's evidence leak."""
    is_error, _payload, text = _call(cfg, "fleet_findings", {}, tmp_path)
    assert is_error is False
    _assert_quiet(text, where="findings")
    assert NX not in text
    assert "profiles/<redacted>/workspace/repo" in text

    # The snapshot shares the same emission boundary even when it carries no evidence.
    is_error, _payload, snapshot = _call(cfg, "fleet_snapshot", {}, tmp_path)
    assert is_error is False
    _assert_quiet(snapshot, where="snapshot")
    assert NX not in snapshot


def _snapshot_node(cfg: Config, tmp_path: Path) -> dict[str, Any]:
    is_error, payload, _text = _call(cfg, "fleet_snapshot", {}, tmp_path)
    assert is_error is False
    return payload["value"]["homes"][0]


def test_heartbeat_and_platform_rows_drop_denied_mentions(
    cfg: Config, home: Path, tmp_path: Path
) -> None:
    """NULL-profile heartbeat naming a denied profile is dropped, not ``profile:unknown``."""
    node = _snapshot_node(cfg, tmp_path)
    heartbeats = node["gateway"]["gateway.heartbeats"]
    assert heartbeats["state"] == "ok"
    rows = heartbeats["value"]["rows"]
    backend_ids = [row["backend_id"] for row in rows]
    assert f"qa-{NX}-orphan" not in backend_ids
    # Allowed and genuinely unattributed rows stay answerable.
    assert "qa-live" in backend_ids
    assert "qa-hostlevel" in backend_ids

    platforms = node["gateway"]["gateway.state"]["value"]["platforms"]
    names = [row["platform"] for row in platforms]
    assert f"{NX}-plugin" not in names

    # Denied-vs-absent: the same tree without the planted rows lists identically.
    plain = build_qa_home(tmp_path / "plain")
    plain_cfg = qa_config(plain)
    plain_node = _snapshot_node(plain_cfg, tmp_path)
    assert [
        r["backend_id"] for r in plain_node["gateway"]["gateway.heartbeats"]["value"]["rows"]
    ] == (backend_ids)
    assert [
        r["platform"] for r in plain_node["gateway"]["gateway.state"]["value"]["platforms"]
    ] == names


# --- C3: comment stats and denied-only bodies ----------------------------------------


def test_comment_rows_fail_closed_for_a_hidden_author(cfg: Config, tmp_path: Path) -> None:
    """Length and ``has_body`` are withheld; the row itself is kept for the cursor."""
    is_error, payload, text = _call(
        cfg,
        "fleet_task_comments",
        {"board": ALPHA, "task_id": "qaT1", "include_body": True, "limit": 10},
        tmp_path,
    )
    assert is_error is False
    _assert_quiet(text, where="comments")
    value = payload["value"]
    hidden = [row for row in value["comments"] if row["author"] is None]
    assert len(hidden) == 1, "the hidden-authored row must still occupy its cursor slot"
    row = hidden[0]
    assert row["chars"] is None
    assert row["has_body"] is False
    assert row["body"] is None
    assert row["body_truncated"] is False
    assert value["total"] == 2, "hidden-authored comments are excluded from the total"
    assert value["count"] == value["total"] == 2, (
        "count must report visible rows, not the raw page incl. hidden placeholders"
    )
    assert len([r for r in value["comments"] if r["author"] is not None]) == 2


def test_comment_cursor_is_stable_across_hidden_rows(cfg: Config, tmp_path: Path) -> None:
    """Repeating an offset returns the same page; the walk terminates once, fully."""

    def page(offset: int) -> dict[str, Any]:
        is_error, payload, _text = _call(
            cfg,
            "fleet_task_comments",
            {"board": ALPHA, "task_id": "qaT1", "limit": 1, "offset": offset},
            tmp_path,
        )
        assert is_error is False
        return payload["value"]

    def page_key(value: dict[str, Any]) -> tuple[Any, ...]:
        # Freshness fields (``read_at``/ages) move with the clock; the page must not.
        return (
            [row["id"] for row in value["comments"]],
            value["offset"],
            value["next_offset"],
            value["has_more"],
            value["total"],
        )

    first = page(0)
    assert page_key(page(0)) == page_key(first)
    assert first["total"] == 2
    assert first["has_more"] is True
    assert first["next_offset"] == 1

    second = page(int(first["next_offset"]))
    assert page_key(page(1)) == page_key(second)
    assert len(second["comments"]) == 1
    assert second["next_offset"] == 2

    third = page(2)
    assert page_key(page(2)) == page_key(third)
    assert third["has_more"] is False
    assert third["next_offset"] is None
    assert third["comments"][0]["chars"] is None  # the hidden row, fail-closed

    # Both visible rows plus the hidden one are reachable exactly once.
    seen = [first["comments"][0]["id"], second["comments"][0]["id"], third["comments"][0]["id"]]
    assert len(set(seen)) == 3


def test_comments_document_stays_inside_the_65536_byte_guard(
    cfg: Config, home: Path, tmp_path: Path
) -> None:
    """A board stuffed with long comments still answers inside the contract budget."""
    board_db = home / "kanban" / "boards" / ALPHA / "kanban.db"
    conn = sqlite3.connect(board_db)
    try:
        conn.executemany(
            "INSERT INTO task_comments (task_id, author, body, created_at) VALUES (?, ?, ?, ?)",
            [("qaT2", LIVE, "x" * 400, 1_700_000_000 + index) for index in range(300)],
        )
        conn.commit()
    finally:
        conn.close()

    is_error, payload, text = _call(
        cfg,
        "fleet_task_comments",
        {"board": ALPHA, "task_id": "qaT2", "include_body": True, "limit": 500},
        tmp_path,
    )
    assert is_error is False
    assert _doc_size(payload) <= COMMENTS_BUDGET_BYTES
    _assert_quiet(text, where="comments-budget")


def test_task_detail_denied_only_body_collapses_to_absent(
    cfg: Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F-2: a denied-only body is *structurally identical* to an absent body.

    The hide is owner-approved (2026-12-13), but publishing ``body_omitted: true`` /
    ``body_chars: null`` made "hidden body exists" distinguishable from "no body".  qaT4
    (body names only NX) and qaT6 (no body at all) must now differ only in id/title —
    never in a marker, a char count or a reason clause.  The clock is pinned so the two
    envelopes compare strictly.
    """
    from hermes_fleetwatch.mcp_server import tools as tools_mod

    pinned = int(time.time())  # one instant for both calls: ``read_at`` must not tick
    monkeypatch.setattr(tools_mod, "_now", lambda read_at=None: pinned)

    denied = _call(cfg, "fleet_task_detail", {"board": ALPHA, "task_id": "qaT4"}, tmp_path)
    absent = _call(cfg, "fleet_task_detail", {"board": ALPHA, "task_id": "qaT6"}, tmp_path)
    assert denied[0] is absent[0] is False
    _assert_quiet(denied[2], where="F-2:denied-body")
    _assert_quiet(absent[2], where="F-2:absent-body")

    def comparable(payload: dict[str, Any]) -> dict[str, Any]:
        """The whole payload minus the two fields that legitimately name the task."""
        value = {k: v for k, v in payload["value"].items() if k != "task_id"}
        task = {
            k: v
            for k, v in payload["value"]["task"].items()
            if k not in ("id", "title", "title_chars")
        }
        value["task"] = task
        return {**{k: v for k, v in payload.items() if k != "value"}, "value": value}

    assert comparable(denied[1]) == comparable(absent[1])

    for label, payload in (("denied", denied[1]), ("absent", absent[1])):
        task = payload["value"]["task"]
        assert task["body"] is None, label
        assert task["body_chars"] == 0, label
        assert task["has_body"] is False, label
        assert task["body_truncated"] is False, label
        # No oracle marker anywhere — not on the task, not on the document.
        assert "body_omitted" not in task, label
        assert "body_omitted" not in payload["value"], label
        assert "outside the allowlist" not in payload["reason"], label


def test_task_detail_keeps_an_allowed_body(cfg: Config, tmp_path: Path) -> None:
    """Positive control: the collapse is not a blanket body hide."""
    is_error, payload, _text = _call(
        cfg, "fleet_task_detail", {"board": ALPHA, "task_id": "qaT1"}, tmp_path
    )
    assert is_error is False
    task = payload["value"]["task"]
    assert task["body"] is not None
    assert task["has_body"] is True
    assert task["body_chars"] == len(task["body"])
    assert "body_omitted" not in payload["value"]
    assert "body_omitted" not in task


def test_task_detail_keeps_a_mixed_body_under_the_existing_permission(
    cfg: Config, tmp_path: Path
) -> None:
    """A body naming an allowed profile too is board prose: emitted, redacted, documented."""
    is_error, payload, text = _call(
        cfg, "fleet_task_detail", {"board": ALPHA, "task_id": "qaT5"}, tmp_path
    )
    assert is_error is False
    task = payload["value"]["task"]
    assert task["body"] is not None
    assert task["has_body"] is True
    assert task["body_chars"] == len(task["body"])
    assert "body_omitted" not in payload["value"]
    # Honest documentation of the residual: mixed free text may still carry the name.
    assert NX in text


# --- C1: shared-log id scrubbing ------------------------------------------------------


def test_scrub_shared_id_grammar_is_narrow() -> None:
    """Only the four documented shapes are rewritten; neighbours keep their bytes."""
    tokens = [SHARED_IDS[k] for k in ("task", "deleg", "session", "kanban")]
    assert logs_mod.SCRUBBED_ID == SCRUBBED_ID  # type: ignore[attr-defined]
    text = "start " + " ".join(tokens) + " end"
    scrubbed = _scrub_shared_ids(text, enabled=True)
    assert scrubbed.count(SCRUBBED_ID) == 4
    assert "start" in scrubbed and "end" in scrubbed

    # Disabled restores the exact input (the documented escape hatch).
    assert _scrub_shared_ids(text, enabled=False) == text

    near_misses = "xt_a1b2c3d4 t_a1b2c3d 20261208_101112_cafebabeX zz_kb_55667788"
    assert _scrub_shared_ids(near_misses, enabled=True) == near_misses


def test_shared_log_samples_scrub_and_allowed_profiles_keep_ids(
    cfg: Config, home: Path, tmp_path: Path
) -> None:
    """The shared root sample is scrubbed; the allowed profile log is untouched."""
    groups = collect_logs(home, cfg, now=None)["anomalies"]["value"]["groups"]
    assert groups, "the fixture must produce at least one anomaly group"

    shared = [group for group in groups if group["profile"] is None]
    assert shared
    for group in shared:
        sample = group["sample"]
        assert SCRUBBED_ID in sample
        for token in (SHARED_IDS["session"], SHARED_IDS["deleg"], SHARED_IDS["kanban"]):
            assert token not in sample

    allowed = [group for group in groups if group["profile"] == LIVE]
    assert allowed
    assert any(SHARED_IDS["task"] in group["sample"] for group in allowed)

    # The same document through the tool boundary, so the samples are the emitted ones.
    is_error, _payload, text = _call(cfg, "fleet_snapshot", {}, tmp_path)
    assert is_error is False
    assert SCRUBBED_ID in text
    assert SHARED_IDS["session"] not in text
    assert SHARED_IDS["deleg"] not in text
    assert SHARED_IDS["kanban"] not in text


def test_scrub_flag_false_restores_shared_ids(home: Path) -> None:
    """``logs.scrub_shared_ids=false`` is honoured, exactly as documented."""
    mapping = qa_mapping(home)
    mapping["logs"] = {"scrub_shared_ids": False}
    cfg = Config.from_mapping(mapping)
    groups = collect_logs(home, cfg, now=None)["anomalies"]["value"]["groups"]
    shared_text = "\n".join(group["sample"] for group in groups if group["profile"] is None)
    assert SCRUBBED_ID not in shared_text
    for token in (SHARED_IDS["session"], SHARED_IDS["deleg"], SHARED_IDS["kanban"]):
        assert token in shared_text


# --- cross-tool sweeps: 18 tools x in-process / HTTP / stdio ---------------------------


def test_every_tool_hides_q1b_channels_in_process(cfg: Config, tmp_path: Path) -> None:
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
        is_error, payload, text = _call(cfg, name, arguments, tmp_path)
        assert is_error is False, name
        _assert_quiet(text, where=f"q1b:{name}")
        assert _doc_size(payload) <= BUDGET_BYTES, name


def test_every_tool_hides_q1b_channels_over_http(cfg: Config) -> None:
    server = server_mod.build_server(cfg, host="127.0.0.1", port=8765)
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
        _assert_quiet(text, where=f"q1b:http:{name}")
        assert _doc_size(json.loads(text)) <= BUDGET_BYTES, name


def test_every_tool_hides_q1b_channels_over_stdio(home: Path, tmp_path: Path) -> None:
    config_path = write_qa_config(tmp_path / "q1b.json", qa_mapping(home))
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
        _assert_quiet(text, where=f"q1b:stdio:{name}")
        assert _doc_size(json.loads(text)) <= BUDGET_BYTES, name


# --- denied-vs-absent and empty-allowlist parity --------------------------------------


def test_denied_and_absent_worker_targets_share_one_envelope(
    cfg: Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The only changed tool that takes a subject argument answers identically.

    CI on head ``1d4f3e2`` was red here: the wall clock ticked a whole second between
    the two calls, so ``last_claim_age_s`` moved 140 -> 141 while every other field
    stayed equal.  The age is derived solely from ``tools._now()`` — the same injectable
    clock seam ``_now(read_at=...)`` exposes to tests — so the fix pins that reference
    clock to one instant for both calls.  The comparison then runs with NO excluded
    fields at all: the two envelopes must be byte-identical structures, not
    "identical after dropping whatever moved".  The deliberate ``sleep`` re-creates the
    second-boundary crossing that broke CI; with the clock pinned the pair stays
    deterministic anyway, and the positive-control assertions below prove the field is
    a real clock-derived value rather than something blanked out.
    """
    from hermes_fleetwatch.mcp_server import tools as tools_mod

    pinned = int(time.time()) + 100_000  # every planted claim stays positively aged
    monkeypatch.setattr(tools_mod, "_now", lambda read_at=None: pinned)

    denied = _call(cfg, "fleet_workers", {"board": ALPHA, "profile": NX}, tmp_path)
    time.sleep(1.05)  # the exact condition that produced the 140 vs 141 CI flake
    absent = _call(cfg, "fleet_workers", {"board": ALPHA, "profile": MISSING}, tmp_path)
    assert denied[0] is absent[0]
    assert denied[1] == absent[1]  # strict under the pinned clock: nothing excluded
    assert NX not in denied[2]

    # Positive control: the equality is a shared answer, not erased fields.  Under the
    # pinned clock the age must still be a computed integer, equal to the pinned stamp
    # minus the board's own last claim, and the envelope must carry the pinned stamp.
    value = denied[1]["value"]
    entry = value["boards"][0]
    assert entry["last_claim_at"] is not None, "the fixture must plant a claim"
    assert entry["last_claim_age_s"] == pinned - entry["last_claim_at"]
    assert value["last_claim_age_s"] == pinned - value["last_claim_at"]
    assert denied[1]["read_at"] == pinned


def test_empty_allowlist_denies_every_changed_surface(home: Path, tmp_path: Path) -> None:
    """With no allowed profiles, every planted Q1b channel stays invisible."""
    cfg = qa_config(home, allow=())
    for name, arguments in TOOL_CALLS.items():
        is_error, _payload, text = _call(cfg, name, arguments, tmp_path)
        assert is_error is False, name
        _assert_quiet(text, where=f"empty:{name}")
    # C4 paths and canaries are gone from the surfaces that can still answer.
    for name, arguments in (
        ("fleet_snapshot", {}),
        ("fleet_findings", {}),
        ("fleet_task_comments", {"board": ALPHA, "task_id": "qaT1", "include_body": True}),
        ("fleet_task_detail", {"board": ALPHA, "task_id": "qaT4"}),
    ):
        _is_error, _payload, text = _call(cfg, name, arguments, tmp_path)
        for token in (NX, *all_sentinels()):
            assert token not in text, f"{name} leaked {token!r} under an empty allowlist"
