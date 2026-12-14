"""FM-39 Phase A identity *matrix* (design §6, PR-A2).

The contract tests (``tests/test_node_key_contract.py``) pin the shape of one identity
block; this module pins the behaviour across the fleet-level axes the design §6 matrix
names, using only synthetic homes:

* **upgrade** — a new gateway ``code_sha`` churns only the legacy ``node_id`` version
  segment; ``node_key``/scope stay put and boards/workers stay ``|noversion``-immune
  (their documented Phase A quirk, not a defect to "fix" here — Phase B is owner-gated);
* **clone** — one install id on two hosts is ``ambiguous`` on all five publishers and is
  never merged;
* **identical basename** (A-core review F4) — two homes that share a basename under one
  install are indistinguishable by ``node_key_scope``; the ``--node`` prefix join fails
  closed, and the schema annotation says so in words;
* **two homes, one install** — two scopes, no ambiguity;
* **missing install_id** — provisional/null everywhere and never reachable by prefix;
* **board slug vs home basename** — two namespaces that never cross-join;
* **``--node`` precedence** — configured name, then basename, then ``node_key`` prefix.

Phase A only: no assertion here anticipates Phase B identifier changes.
"""

from __future__ import annotations

import json
import socket
import time
from pathlib import Path
from typing import Any

import pytest

from hermes_fleetwatch.core import snapshot as snapshot_mod
from hermes_fleetwatch.core.config import Config
from hermes_fleetwatch.mcp_server import tools as tools_mod
from tests.fixtures import INSTALL_ID, build_hermes_home, create_board_db

#: A second install id that shares this prefix with :data:`INSTALL_ID` on purpose.
OTHER_INSTALL_ID = "fedcba9876543210fedcba9876543210"
#: The ``code_sha`` seeded by ``tests.fixtures.build_hermes_home``.
VERSION_A = "deadbeefcafe1234"
#: A stand-in "next Hermes release" for the upgrade axis.
VERSION_B = "cafebabe0badf00d"
#: The builder's own hostname fallback, so the pins stay machine-independent.
REAL_HOST = socket.gethostname() or "unknown"

#: The F4 sentence the five schemas must carry verbatim (identical text in all five).
BASENAME_LIMITATION = (
    "Two homes that share a basename under one install publish the same node_key_scope "
    "and cannot be told apart by node_key; an --node prefix that matches both fails "
    "closed, and disambiguating them without publishing an absolute path is Phase B work."
)

SCHEMA_DIR = Path(tools_mod.__file__).resolve().parents[1] / "schema"


def _home(root: Path, name: str, install_id: str | None = INSTALL_ID) -> Path:
    """A synthetic home whose directory *basename* is ``name`` (the scope label)."""
    home = build_hermes_home(root / name)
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


def _kanban_cfg(*homes: Path, include: tuple[str, ...] = ("default", "alpha")) -> Config:
    return Config.from_mapping(
        {"homes": [str(home) for home in homes], "boards": {"include": list(include)}}
    )


def _add_board(home: Path, slug: str) -> None:
    """Add an extra empty board to a synthetic home (fixtures ship ``default``/``alpha``)."""
    target = home / "kanban" / "boards" / slug
    target.mkdir(parents=True)
    (target / "board.json").write_text(
        json.dumps({"slug": slug, "name": slug.title()}), encoding="utf-8"
    )
    create_board_db(target / "kanban.db").close()


def _set_gateway_version(home: Path, code_sha: str) -> None:
    """Rewrite ``gateway_state.json`` as a *fresh* record naming ``code_sha``."""
    path = home / "gateway_state.json"
    state = json.loads(path.read_text(encoding="utf-8"))
    state["code_sha"] = code_sha
    state["updated_at"] = int(time.time())
    path.write_text(json.dumps(state), encoding="utf-8")


def _publishers(cfg: Config) -> dict[str, list[dict[str, Any]]]:
    """The identity blocks of all five publishing tools, grouped by tool."""
    snapshot = [
        entry["node"]["value"] for entry in tools_mod.snapshot_document(cfg)["value"]["homes"]
    ]
    status = [row["identity"] for row in tools_mod.status_document(cfg)["value"]["nodes"]]
    findings = [row["identity"] for row in tools_mod.findings_document(cfg)["value"]["findings"]]
    boards = [row["host"] for row in tools_mod.kanban_boards_document(cfg)["value"]["boards"]]
    workers = [row["host"] for row in tools_mod.kanban_workers_document(cfg)["value"]["boards"]]
    return {
        "snapshot": snapshot,
        "status": status,
        "findings": findings,
        "boards": boards,
        "workers": workers,
    }


# --- (a) upgrade -------------------------------------------------------------------


def test_upgrade_churns_only_the_legacy_version_segment(tmp_path: Path) -> None:
    """A new ``code_sha`` moves the ``node_id`` tail; the permanent key does not move."""
    home = _home(tmp_path, "alpha")
    cfg = _kanban_cfg(home)

    before = _publishers(cfg)
    _set_gateway_version(home, VERSION_B)
    after = _publishers(cfg)

    first, second = before["snapshot"][0], after["snapshot"][0]
    assert first["node_id"] == f"{INSTALL_ID}|{REAL_HOST}|{VERSION_A}"
    assert second["node_id"] == f"{INSTALL_ID}|{REAL_HOST}|{VERSION_B}"
    # Exactly the third segment moved.
    assert first["node_id"].split("|")[:2] == second["node_id"].split("|")[:2]
    assert first["node_id"].split("|")[2] != second["node_id"].split("|")[2]
    # The permanent contract is unchanged by the upgrade.
    assert first["node_key"] == second["node_key"] == INSTALL_ID
    assert first["node_key_scope"] == second["node_key_scope"]
    assert first["home_rel"] == second["home_rel"] == "alpha"
    assert first["provisional"] is second["provisional"] is False
    assert first["ambiguous"] is second["ambiguous"] is False
    assert (first["version_segment"], second["version_segment"]) == (VERSION_A, VERSION_B)

    # findings/status follow the snapshot path's live version …
    for tool in ("status", "findings"):
        assert {block["node_id"] for block in before[tool]} == {first["node_id"]}
        assert {block["node_id"] for block in after[tool]} == {second["node_id"]}
        assert all(block["node_key"] == INSTALL_ID for block in before[tool] + after[tool])


def test_upgrade_leaves_boards_and_workers_noversion_immune(tmp_path: Path) -> None:
    """Boards/workers pass no version at all: byte-identical across the upgrade.

    This is their documented Phase A quirk (design §4: the ``node_id`` values are
    byte-preserved; Phase B would align them and is explicitly NOT authorized here).
    """
    home = _home(tmp_path, "alpha")
    cfg = _kanban_cfg(home)

    before = _publishers(cfg)
    _set_gateway_version(home, VERSION_B)
    after = _publishers(cfg)

    assert before["boards"] and before["workers"]
    for tool in ("boards", "workers"):
        assert len(before[tool]) == len(after[tool])
        # Whole host block, byte for byte: the upgrade is invisible to these publishers.
        assert before[tool] == after[tool]
        for block in before[tool] + after[tool]:
            assert block["version_segment"] == "noversion"
            assert block["node_id"] == f"{INSTALL_ID}|{REAL_HOST}|noversion"
            assert block["node_id"].endswith("|noversion")
            assert block["node_key"] == INSTALL_ID


# --- (b) clone ---------------------------------------------------------------------


def test_clone_marks_all_five_publishers_ambiguous_and_never_merges(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Same install id, two host attributes: fail closed on every publishing surface."""
    first = _home(tmp_path / "one", "first")
    second = _home(tmp_path / "two", "second")
    _add_board(second, "beta")
    real = snapshot_mod.node_id

    def fake_node_id(home: Path, **kwargs: Any) -> dict[str, Any]:
        hostname = "clone-b" if Path(home) == second else "clone-a"
        return real(home, hostname=hostname, version=kwargs.get("version"))

    monkeypatch.setattr(snapshot_mod, "node_id", fake_node_id)
    monkeypatch.setattr(tools_mod, "node_id", fake_node_id)
    cfg = _kanban_cfg(first, second, include=("default", "alpha", "beta"))

    published = _publishers(cfg)
    assert {block["node_key"] for blocks in published.values() for block in blocks} == {INSTALL_ID}
    for tool, blocks in published.items():
        assert blocks, tool
        assert all(block["ambiguous"] is True for block in blocks), tool

    # Never merged: each home keeps its own row/scope, flagged rather than folded.
    assert len(published["snapshot"]) == 2
    assert len(published["status"]) == 2
    assert {block["node_key_scope"]["home"] for block in published["snapshot"]} == {
        "first",
        "second",
    }
    assert {block["hostname"] for block in published["snapshot"]} == {"clone-a", "clone-b"}
    # Boards publish one row per slug; both homes are still represented (distinct slugs),
    # so the collision reaches the published rows too.
    assert {row["board"] for row in tools_mod.kanban_boards_document(cfg)["value"]["boards"]} == {
        "default",
        "alpha",
        "beta",
    }
    assert {block["node_key_scope"]["home"] for block in published["boards"]} == {
        "first",
        "second",
    }


# --- (c) identical basename (A-core review F4) -------------------------------------


def test_identical_basenames_share_a_scope_and_the_prefix_join_fails_closed(
    tmp_path: Path,
) -> None:
    """Two homes, one install id, the *same* basename: scope cannot tell them apart.

    This pins current behaviour (not an aspiration): the scope dicts are identical,
    nothing is flagged ``ambiguous`` (one host, so no §3 collision), and the only
    mitigation is the fail-closed ``--node`` prefix join.
    """
    first = _home(tmp_path / "a", "alpha")
    second = _home(tmp_path / "b", "alpha")
    assert first != second
    cfg = _cfg(first, second)

    nodes = [entry["node"]["value"] for entry in tools_mod.snapshot_document(cfg)["value"]["homes"]]
    assert len(nodes) == 2
    assert (
        nodes[0]["node_key_scope"]
        == nodes[1]["node_key_scope"]
        == {
            "node_key": INSTALL_ID,
            "home": "alpha",
        }
    )
    assert nodes[0]["home_rel"] == nodes[1]["home_rel"] == "alpha"
    assert all(node["ambiguous"] is False for node in nodes)

    refused = tools_mod.status_document(cfg, node=INSTALL_ID[:8])
    assert refused["state"] == "unknown"
    assert refused["code"] == "E_SCHEMA_MISMATCH"
    assert "more than one node_key" in refused["reason"]
    assert refused["value"]["items"] == []

    # Pre-existing nuance, unchanged in Phase A: a *basename* match never narrowed to a
    # single home, so it still returns the full scope (the comment in the contract suite
    # pins the same quirk).
    by_basename = tools_mod.status_document(cfg, node="alpha")
    assert by_basename["state"] == "ok"
    assert len(by_basename["value"]["nodes"]) == 2


def test_identity_schema_names_the_identical_basename_limitation() -> None:
    """F4 must be *named* in the published annotation, identically in all five files."""
    documents = {
        path.name: json.loads(path.read_text(encoding="utf-8"))
        for path in SCHEMA_DIR.glob("fleet_*.json")
    }
    five = [
        "fleet_snapshot.json",
        "fleet_findings.json",
        "fleet_status.json",
        "fleet_boards.json",
        "fleet_workers.json",
    ]
    assert set(five) <= set(documents)
    annotations = [documents[name]["x-identity-schema"] for name in five]
    assert all(annotation == annotations[0] for annotation in annotations)
    home_description = annotations[0]["properties"]["node_key_scope"]["properties"]["home"][
        "description"
    ]
    assert BASENAME_LIMITATION in home_description
    # The limitation is disclosed where the scope is defined, not smuggled into a note.
    assert "Phase B" in home_description


# --- (d) two homes, one install ----------------------------------------------------


def test_two_homes_one_install_are_two_scopes_without_ambiguity(tmp_path: Path) -> None:
    first = _home(tmp_path / "a", "first")
    second = _home(tmp_path / "b", "second")
    cfg = _cfg(first, second)

    nodes = [entry["node"]["value"] for entry in tools_mod.snapshot_document(cfg)["value"]["homes"]]
    assert [node["node_key"] for node in nodes] == [INSTALL_ID, INSTALL_ID]
    assert {node["node_key_scope"]["home"] for node in nodes} == {"first", "second"}
    assert len({json.dumps(node["node_key_scope"], sort_keys=True) for node in nodes}) == 2
    assert all(node["ambiguous"] is False for node in nodes)
    # The join key is the pair, never the bare install id.
    rows = tools_mod.status_document(cfg)["value"]["nodes"]
    assert len(rows) == 2
    assert all(row["identity"]["ambiguous"] is False for row in rows)


# --- (e) missing install_id --------------------------------------------------------


def test_missing_install_id_is_provisional_on_all_five_publishers(tmp_path: Path) -> None:
    home = _home(tmp_path, "prov", install_id=None)
    cfg = _kanban_cfg(home)

    published = _publishers(cfg)
    for tool, blocks in published.items():
        assert blocks, tool
        for block in blocks:
            assert block["install_id"] is None
            assert block["node_key"] is None
            assert block["node_key_scope"] is None
            assert block["provisional"] is True
            assert block["durable"] is False
            assert block["ambiguous"] is False
            assert block["home_rel"] == "prov"
            # Two-segment provisional id: the host attribute plus the publisher's own
            # version segment (live code_sha on snapshot/status/findings; boards/workers
            # keep their documented Phase A ``noversion`` tail).
            tail = "noversion" if tool in ("boards", "workers") else VERSION_A
            assert block["node_id"] == f"{block['hostname']}|{tail}"
            assert block["node_id"].count("|") == 1
            assert block["reason"] == "install_id not found — Hermes may be uninitialized"

    snapshot = tools_mod.snapshot_document(cfg)["value"]["homes"][0]["node"]
    assert snapshot["state"] == "unknown"
    assert snapshot["code"] == "E_NOT_FOUND"


def test_provisional_home_is_unreachable_by_any_node_key_prefix(tmp_path: Path) -> None:
    durable = _home(tmp_path / "a", "durable")
    provisional = _home(tmp_path / "b", "provisional", install_id=None)
    cfg = _cfg(durable, provisional)

    doc = tools_mod.status_document(cfg, node=INSTALL_ID[:8])
    assert [row["identity"]["node_key"] for row in doc["value"]["nodes"]] == [INSTALL_ID]
    # An empty filter still matches nothing (A-core review F2 behavior pinned here too).
    assert tools_mod.status_document(cfg, node="")["state"] == "unknown"


# --- (f) board slug vs home basename -----------------------------------------------


def test_board_slug_and_home_basename_are_separate_axes(tmp_path: Path) -> None:
    """The same string may be a board slug and a home basename; it must not cross-join."""
    alpha_home = _home(tmp_path / "a", "alpha")
    other_home = _home(tmp_path / "b", "second")
    # Both fixture homes already hold a board named ``alpha``: one slug, two homes.
    cfg = _kanban_cfg(alpha_home, other_home)

    boards = tools_mod.kanban_boards_document(cfg)["value"]["boards"]
    alpha_rows = [row for row in boards if row["board"] == "alpha"]
    assert len(alpha_rows) == 1
    alpha_row = alpha_rows[0]
    assert alpha_row["duplicate_homes"] is True
    # Board axis and home axis both read "alpha" here, but they are separate fields …
    assert alpha_row["board"] == "alpha"
    assert alpha_row["host"]["home_rel"] == "alpha"
    assert alpha_row["host"]["node_key_scope"]["home"] == "alpha"
    # … and the identity block carries no board field at all (no cross-join key).
    assert "board" not in alpha_row["host"]
    assert set(alpha_row["host"]["node_key_scope"]) == {"node_key", "home"}

    # The second home did not acquire the home scope "alpha" just by holding that board.
    rows = tools_mod.status_document(cfg, node="alpha")["value"]["nodes"]
    assert {row["identity"]["node_key_scope"]["home"] for row in rows} == {"alpha", "second"}


# --- (g) --node precedence ---------------------------------------------------------


def test_node_filter_precedence_is_name_then_basename_then_prefix(tmp_path: Path) -> None:
    """Deterministic order, pinned end to end (design §4 keeps the legacy chain).

    A configured name resolves first (and, without a single local home, refuses to read
    a remote), then a home basename returns the full configured scope (the legacy
    no-narrowing behavior), and only then may a durable ``node_key`` prefix select one
    home.
    """
    alpha_home = _home(tmp_path / "a", "alpha")
    beta_home = _home(tmp_path / "b", "beta")

    # 1. Configured node name wins over the basename branch.
    named = Config.from_mapping(
        {"homes": [str(alpha_home), str(beta_home)], "nodes": [{"name": "alpha"}]}
    )
    by_name = tools_mod.status_document(named, node="alpha")
    assert by_name["state"] == "unknown"
    assert by_name["code"] == "E_SCHEMA_MISMATCH"
    assert "names a remote node" in by_name["reason"]

    disabled = Config.from_mapping(
        {
            "homes": [str(alpha_home), str(beta_home)],
            "nodes": [{"name": "alpha", "enabled": False}],
        }
    )
    assert "is disabled in config" in tools_mod.status_document(disabled, node="alpha")["reason"]

    # 2. A home basename wins over the node_key prefix. ``0123ab`` is both the basename
    #    of one home and the shared prefix of both install ids: the prefix branch would
    #    refuse with two matches, the basename branch returns the full scope.
    hex_named = _home(tmp_path / "c", "0123", INSTALL_ID)
    hex_other = _home(tmp_path / "d", "other", "0123ab" + "0" * 26)
    ambiguous_prefix = _cfg(hex_named, hex_other)
    by_basename = tools_mod.status_document(ambiguous_prefix, node="0123")
    assert by_basename["state"] == "ok"
    assert len(by_basename["value"]["nodes"]) == 2
    # The same prefix on a config without that basename fails closed.
    plain = _cfg(
        _home(tmp_path / "e", "left", INSTALL_ID),
        _home(tmp_path / "f", "right", "0123ab" + "0" * 26),
    )
    refused = tools_mod.status_document(plain, node="0123")
    assert refused["state"] == "unknown"
    assert "more than one node_key" in refused["reason"]

    # 3. With no name/basename match, a durable prefix selects exactly one home.
    two_installs = _cfg(
        _home(tmp_path / "g", "install-a", INSTALL_ID),
        _home(tmp_path / "h", "install-b", OTHER_INSTALL_ID),
    )
    first = tools_mod.status_document(two_installs, node=INSTALL_ID[:8])
    assert len(first["value"]["nodes"]) == 1
    assert first["value"]["nodes"][0]["identity"]["node_key"] == INSTALL_ID
    second = tools_mod.status_document(two_installs, node=OTHER_INSTALL_ID[:8])
    assert len(second["value"]["nodes"]) == 1
    assert second["value"]["nodes"][0]["identity"]["node_key"] == OTHER_INSTALL_ID
