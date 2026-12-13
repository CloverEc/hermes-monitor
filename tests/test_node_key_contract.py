"""FM-39 Phase A: the additive ``node_key`` identity contract (design §3/§4).

``node_key`` is the install id: the permanent join key. ``node_key_scope`` pins it to
one normalized home, so two homes under one install are two scopes while a *copied*
install id seen on a different host is marked ``ambiguous`` and never silently merged.
Everything here is additive: the legacy ``node_id`` strings stay byte-identical
(``tests/test_nodes_contract.py`` pins them), and boards/workers still publish
``|noversion`` tails until Phase B.

Fixtures are synthetic: throw-away homes built by ``tests.fixtures``, no live state.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest

from hermes_fleetwatch.core import nodes as nodes_mod
from hermes_fleetwatch.core import snapshot as snapshot_mod
from hermes_fleetwatch.core.config import Config
from hermes_fleetwatch.mcp_server import tools as tools_mod
from tests.fixtures import INSTALL_ID, build_hermes_home

OTHER_INSTALL_ID = "fedcba9876543210fedcba9876543210"

IDENTITY_KEYS = {
    "node_key",
    "node_key_scope",
    "home_rel",
    "version_segment",
    "provisional",
    "ambiguous",
}


def _home(tmp_path: Path, name: str = "alpha", install_id: str | None = INSTALL_ID) -> Path:
    # ``build_hermes_home`` always makes ``<root>/hermes``; rename so the basename is the
    # scope label we want (``home_rel`` is the basename by design).
    home = build_hermes_home(tmp_path / name)
    renamed = home.parent / name
    home.rename(renamed)
    home = renamed
    if install_id is None:
        (home / "install_id").unlink()
    else:
        (home / "install_id").write_text(install_id + "\n", encoding="utf-8")
    return home


def _cfg(*homes: Path) -> Config:
    return Config.from_mapping({"homes": [str(home) for home in homes]})


def _kanban_cfg(*homes: Path) -> Config:
    """A scope that allowlists the two fixture boards (``include`` is empty by default)."""
    return Config.from_mapping(
        {
            "homes": [str(home) for home in homes],
            "boards": {"include": ["default", "alpha"]},
        }
    )


def _snapshot_entries(doc: dict[str, Any]) -> list[dict[str, Any]]:
    return list(doc["value"]["homes"])


def _snapshot_nodes(doc: dict[str, Any]) -> list[dict[str, Any]]:
    return [entry["node"]["value"] for entry in _snapshot_entries(doc)]


def test_builder_projects_install_id_as_the_node_key(tmp_path: Path) -> None:
    home = _home(tmp_path)
    value = nodes_mod.node_id(home, hostname="box", version="abc1234")["value"]
    assert value["node_key"] == INSTALL_ID
    assert value["node_key_scope"] == {"node_key": INSTALL_ID, "home": "alpha"}
    assert value["home_rel"] == "alpha"
    assert value["version_segment"] == "abc1234"
    assert value["provisional"] is False
    assert value["ambiguous"] is False
    assert value["durable"] is True
    # Phase A: the legacy string is untouched.
    assert value["node_id"] == f"{INSTALL_ID}|box|abc1234"
    assert IDENTITY_KEYS <= set(value)


def test_missing_install_id_is_provisional_and_has_no_scope(tmp_path: Path) -> None:
    value = nodes_mod.node_id(_home(tmp_path, install_id=None), hostname="box", version=None)[
        "value"
    ]
    assert value["node_key"] is None
    assert value["node_key_scope"] is None
    assert value["provisional"] is True
    assert value["durable"] is False
    assert value["version_segment"] == nodes_mod.NO_VERSION
    # Two-segment provisional id, byte-identical to the legacy behavior.
    assert value["node_id"] == "box|noversion"
    assert value["reason"] == nodes_mod.MISSING_INSTALL_ID_REASON


def test_five_publishers_agree_on_key_and_scope(tmp_path: Path) -> None:
    home = _home(tmp_path)
    cfg = _kanban_cfg(home)

    snapshot = _snapshot_nodes(tools_mod.snapshot_document(cfg, now=None))[0]
    status = tools_mod.status_document(cfg)["value"]["nodes"][0]["identity"]
    findings_rows = tools_mod.findings_document(cfg)["value"]["findings"]
    findings = findings_rows[0]["identity"]
    boards = tools_mod.kanban_boards_document(cfg)["value"]["boards"][0]["host"]
    workers = tools_mod.kanban_workers_document(cfg)["value"]["boards"][0]["host"]

    blocks = [snapshot, status, findings, boards, workers]
    assert all(block["node_key"] == INSTALL_ID for block in blocks)
    assert all(
        block["node_key_scope"] == {"node_key": INSTALL_ID, "home": "alpha"} for block in blocks
    )
    assert all(block["home_rel"] == "alpha" for block in blocks)
    assert all(block["provisional"] is False for block in blocks)
    assert all(block["ambiguous"] is False for block in blocks)
    # Same three-segment node_id string everywhere except boards/workers, which keep the
    # pre-existing ``noversion`` tail (Phase B changes that; Phase A must not).
    assert snapshot["node_id"] == status["node_id"] == findings["node_id"]
    if snapshot["version_segment"] != nodes_mod.NO_VERSION:
        assert boards["node_id"].endswith(f"|{nodes_mod.NO_VERSION}")
        assert workers["node_id"].endswith(f"|{nodes_mod.NO_VERSION}")
    assert boards["node_key_scope"] == snapshot["node_key_scope"]


def test_two_homes_one_install_are_two_scopes(tmp_path: Path) -> None:
    first = _home(tmp_path, "first")
    second = _home(tmp_path, "second")
    cfg = _cfg(first, second)

    entries = _snapshot_entries(tools_mod.snapshot_document(cfg))
    nodes = [entry["node"]["value"] for entry in entries]
    assert len(nodes) == 2
    assert {node["node_key"] for node in nodes} == {INSTALL_ID}
    assert {node["node_key_scope"]["home"] for node in nodes} == {"first", "second"}
    assert {entry["home"] for entry in entries} == {str(first), str(second)}
    # Same install, same host: two scopes, never "ambiguous".
    assert all(node["ambiguous"] is False for node in nodes)

    rows = tools_mod.status_document(cfg)["value"]["nodes"]
    assert [row["identity"]["node_key"] for row in rows] == [INSTALL_ID, INSTALL_ID]
    # The join key is the pair, not the bare install id.
    assert len({row["identity"]["node_key_scope"]["home"] for row in rows}) == 2


def test_copied_install_with_differing_host_marks_both_ambiguous(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A clone that copied install_id onto another machine must not join silently."""
    first = _home(tmp_path, "first")
    second = _home(tmp_path, "second")
    real = snapshot_mod.node_id

    def fake_node_id(home: Path, **kwargs: Any) -> dict[str, Any]:
        hostname = "clone-b" if Path(home) == second else "clone-a"
        return real(home, hostname=hostname, version=kwargs.get("version"))

    monkeypatch.setattr(snapshot_mod, "node_id", fake_node_id)
    cfg = _cfg(first, second)

    nodes = _snapshot_nodes(tools_mod.snapshot_document(cfg))
    assert {node["node_key"] for node in nodes} == {INSTALL_ID}
    assert all(node["ambiguous"] is True for node in nodes)
    # Rows are still two separate rows: flagged, never merged into one.
    assert len(nodes) == 2

    rows = tools_mod.status_document(cfg)["value"]["nodes"]
    assert len(rows) == 2
    assert all(row["identity"]["ambiguous"] is True for row in rows)
    assert len({row["identity"]["node_key_scope"]["home"] for row in rows}) == 2


def test_clone_ambiguity_reaches_findings_rows_and_worker_hosts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F1 regression: the flag must land on findings rows and worker host blocks too.

    Review found only snapshot/status exercised it; boards and workers resolve identity
    through their own module bindings, so this pins the full publisher set.
    """
    first = _home(tmp_path, "first")
    second = _home(tmp_path, "second")
    real = snapshot_mod.node_id

    def fake_node_id(home: Path, **kwargs: Any) -> dict[str, Any]:
        hostname = "clone-b" if Path(home) == second else "clone-a"
        return real(home, hostname=hostname, version=kwargs.get("version"))

    monkeypatch.setattr(snapshot_mod, "node_id", fake_node_id)
    monkeypatch.setattr(tools_mod, "node_id", fake_node_id)
    cfg = _kanban_cfg(first, second)

    findings = tools_mod.findings_document(cfg)["value"]["findings"]
    assert findings
    assert all(row["identity"]["ambiguous"] is True for row in findings)

    boards = tools_mod.kanban_workers_document(cfg)["value"]["boards"]
    assert boards
    host_blocks = [row["host"] for row in boards]
    assert all(block["ambiguous"] is True for block in host_blocks)
    # Flagged, never merged: distinct scopes stay distinct rows.
    scopes = {block["node_key_scope"]["home"] for block in host_blocks}
    assert scopes == {"first", "second"}


def test_mark_collisions_flags_every_member_and_never_merges() -> None:
    """The fail-closed primitive: same key, differing host ⇒ every member is ambiguous."""
    first = {"node_key": "a" * 32, "hostname": "one", "ambiguous": False}
    second = {"node_key": "a" * 32, "hostname": "two", "ambiguous": False}
    clean = {"node_key": "b" * 32, "hostname": "one", "ambiguous": False}
    provisional = {"node_key": None, "hostname": "one", "ambiguous": False}
    nodes_mod.mark_collisions([first, second, clean, provisional])
    assert first["ambiguous"] is True
    assert second["ambiguous"] is True
    assert clean["ambiguous"] is False
    # Provisional ids never collide: they carry no key to collide on.
    assert provisional["ambiguous"] is False
    # Still two entries: never merged into a single node.
    assert len([first, second]) == 2


def test_board_and_worker_host_blocks_publish_the_contract(tmp_path: Path) -> None:
    home = _home(tmp_path)
    cfg = _kanban_cfg(home)

    boards = tools_mod.kanban_boards_document(cfg)["value"]["boards"]
    workers = tools_mod.kanban_workers_document(cfg)["value"]["boards"]
    assert boards and workers
    for row in boards + workers:
        host = row["host"]
        assert IDENTITY_KEYS <= set(host)
        assert host["node_key"] == INSTALL_ID
        assert host["node_key_scope"] == {"node_key": INSTALL_ID, "home": "alpha"}
        assert host["home_rel"] == "alpha"
        assert host["provisional"] is False
        assert host["ambiguous"] is False
    # The board slug is still the pre-existing value: Phase A only adds fields.
    assert {row["board"] for row in boards} == {"default", "alpha"}
    assert boards[0]["host"]["node_key"] == workers[0]["host"]["node_key"]


def test_node_filter_adds_node_key_prefix_and_keeps_legacy_matchers(tmp_path: Path) -> None:
    first = _home(tmp_path, "first", INSTALL_ID)
    second = _home(tmp_path, "second", OTHER_INSTALL_ID)
    cfg = _cfg(first, second)

    # Legacy (F3): a home basename is accepted by the matcher but keeps the FULL scope —
    # it never narrowed to that single home pre-PR either (assert 2 proves it; unchanged
    # in Phase A).
    by_name = tools_mod.status_document(cfg, node="first")
    assert len(by_name["value"]["nodes"]) == 2

    # F2: an empty/whitespace-only filter must not match via the empty-string prefix —
    # legacy unknown-node behavior is preserved.
    for blank in ("", "   "):
        empty = tools_mod.status_document(cfg, node=blank)
        assert empty["state"] == "unknown"

    # New: an install-id prefix selects the one matching home.
    by_key = tools_mod.status_document(cfg, node=INSTALL_ID[:8])
    assert by_key["state"] != "unknown"
    assert len(by_key["value"]["nodes"]) == 1
    assert by_key["value"]["nodes"][0]["identity"]["node_key"] == INSTALL_ID

    other = tools_mod.status_document(cfg, node=OTHER_INSTALL_ID[:8])
    assert len(other["value"]["nodes"]) == 1
    assert other["value"]["nodes"][0]["identity"]["node_key"] == OTHER_INSTALL_ID


def test_node_key_prefix_is_refused_when_it_cannot_choose_one_home(tmp_path: Path) -> None:
    first = _home(tmp_path, "first")
    second = _home(tmp_path, "second")
    cfg = _cfg(first, second)

    doc = tools_mod.status_document(cfg, node=INSTALL_ID[:8])
    assert doc["state"] == "unknown"
    assert doc["code"] == "E_SCHEMA_MISMATCH"
    assert "more than one node_key" in doc["reason"]
    assert doc["value"]["items"] == []


def test_provisional_home_is_excluded_from_node_key_matching(tmp_path: Path) -> None:
    durable = _home(tmp_path, "durable", INSTALL_ID)
    provisional = _home(tmp_path, "provisional", None)
    cfg = _cfg(durable, provisional)

    entries = _snapshot_entries(tools_mod.snapshot_document(cfg))
    provisional_node = next(
        entry["node"]["value"] for entry in entries if entry["home"] == str(provisional)
    )
    assert provisional_node["node_key"] is None
    assert provisional_node["provisional"] is True
    assert provisional_node["node_key_scope"] is None

    # Its (absent) key can never match a stable filter: only the durable home answers.
    doc = tools_mod.status_document(cfg, node=INSTALL_ID[:8])
    rows = doc["value"]["nodes"]
    assert [row["identity"]["node_key"] for row in rows] == [INSTALL_ID]
    # The legacy basename matcher still reaches both homes (unchanged behavior).
    assert len(tools_mod.status_document(cfg, node="durable")["value"]["nodes"]) == 2


def test_unknown_node_is_still_refused(tmp_path: Path) -> None:
    cfg = _cfg(_home(tmp_path))
    doc = tools_mod.status_document(cfg, node="not-a-node")
    assert doc["state"] == "unknown"
    assert doc["code"] == "E_SCHEMA_MISMATCH"
    assert "unknown node" in doc["reason"]


def test_memory_and_stdio_agree_on_one_affected_tool(tmp_path: Path) -> None:
    """Structural parity: the served fleet_boards document equals the in-memory one."""
    mcp_stdio = pytest.importorskip("mcp.client.stdio")
    from mcp import ClientSession

    home = _home(tmp_path)
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(
        json.dumps(
            {
                "homes": [str(home)],
                "boards": {"include": ["default", "alpha"]},
            }
        ),
        encoding="utf-8",
    )
    params = mcp_stdio.StdioServerParameters(
        command=sys.executable,
        args=["-m", "hermes_fleetwatch.mcp_server", "--config", str(cfg_path)],
        env={**os.environ},
    )

    async def go() -> dict[str, Any]:
        async with mcp_stdio.stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                result = await session.call_tool("fleet_boards", {})
                assert result.isError is False
                text = "".join(getattr(item, "text", "") or "" for item in result.content)
                return json.loads(text)

    served = asyncio.run(go())
    memory = tools_mod.kanban_boards_document(
        Config.from_mapping(
            {
                "homes": [str(home)],
                "boards": {"include": ["default", "alpha"]},
            }
        )
    )
    # ``value`` carries no clock-derived field; the envelope's ``read_at`` is pinned.
    assert served["value"] == memory["value"]
    assert (
        served["value"]["boards"][0]["host"]["node_key_scope"]
        == memory["value"]["boards"][0]["host"]["node_key_scope"]
    )
