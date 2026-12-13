"""FM-39 Phase A-1: node-key identity CONTRACT / characterization tests.

These tests pin the *verified current* behaviour of the single identity builder
(``hermes_fleetwatch.core.nodes.node_id``) at the Phase A compatibility floor. They
do **not** change production code and must pass byte-for-byte against the Phase A
baseline (6c574d7).

Authoritative design: ``research/FM39-DESIGN-20261213.md``.

Contract points pinned here, keyed to the task/design:

(a) builder determinism + the three known ``install_id|hostname|version`` shapes,
    including the ``NO_VERSION`` (``noversion``) sentinel;
(b) ``install_id`` is an *installation* identity: hostname is an attribute, distinct
    install ids on one hostname are distinct, and the copied-HOME/clone ambiguity
    (same install id, same hostname -> same node_id) is pinned **as-is** for A2 to
    surface via ``node_key``/provisional state — it is not "fixed" here;
(c) the version-argument divergence (snapshot passes the live gateway ``code_sha``;
    boards/workers pass no version) is recorded as a hazard pin for FM-39 D-A
    (Phase B only, owner-gated);
(d) the exact attribute component set of the published identity value;
(e) home/board namespace: identity is home/install-scoped, never board-name-scoped,
    so the same board name under two homes stays two distinct identities;
(f) legacy compatibility surfaces (``snapshot.py`` and the ``fleet_boards`` /
    ``fleet_workers`` documents) still emit the pinned legacy ``node_id`` string;
(g) missing/empty/malformed ``install_id`` yields the code's existing provisional
    (``state=unknown`` / ``E_NOT_FOUND`` / non-durable) answer, unmodified.

Any assertion here that fails later means a *contract* byte value moved; that is a
destructive change and belongs to Phase B with explicit owner approval (FM-39 D-A).
"""

from __future__ import annotations

import socket
import sqlite3
from pathlib import Path

import pytest

from hermes_fleetwatch.core.config import Config
from hermes_fleetwatch.core.nodes import (
    INSTALL_ID_FILENAME,
    MISSING_INSTALL_ID_REASON,
    NO_VERSION,
    node_id,
    read_install_id,
)
from hermes_fleetwatch.core.snapshot import NodeSnapshot, collect_local
from hermes_fleetwatch.mcp_server.tools import (
    kanban_boards_document,
    kanban_workers_document,
)
from tests.fixtures import INSTALL_ID

#: A second, distinct install id (32 lowercase hex) for two-install / two-home cases.
INSTALL_ID_B = "fedcba9876543210fedcba9876543210"

#: Explicit hostname used where the test wants to control the host attribute.
HOST = "thinkpad"

#: Explicit software version standing in for a live gateway ``code_sha``.
VERSION = "a6d60eda"

#: The hostname the builder will actually use when none is passed. Mirrors
#: ``nodes._hostname`` (``socket.gethostname() or "unknown"``) for the normal path.
REAL_HOST = socket.gethostname() or "unknown"

#: The live gateway ``code_sha`` seeded by ``tests.fixtures.build_hermes_home``.
FIXTURE_CODE_SHA = "deadbeefcafe1234"

_MINIMAL_BOARD_SCHEMA = """
CREATE TABLE tasks (
    id TEXT PRIMARY KEY,
    status TEXT,
    created_at INTEGER
);
CREATE TABLE task_events (
    id INTEGER PRIMARY KEY,
    task_id TEXT,
    kind TEXT,
    created_at INTEGER
);
CREATE TABLE task_comments (
    id INTEGER PRIMARY KEY,
    task_id TEXT,
    body TEXT,
    created_at INTEGER
);
CREATE TABLE task_runs (
    id INTEGER PRIMARY KEY,
    task_id TEXT,
    status TEXT,
    started_at INTEGER,
    ended_at INTEGER
);
"""


def _home(tmp_path: Path, name: str, install_id: str | None) -> Path:
    """Create ``tmp_path/name`` with (or without) a valid ``install_id`` file."""
    home = tmp_path / name
    home.mkdir(parents=True, exist_ok=True)
    path = home / INSTALL_ID_FILENAME
    if install_id is None:
        if path.exists():
            path.unlink()
    else:
        path.write_text(install_id + "\n", encoding="utf-8")
    return home


def _write_board(home: Path, slug: str) -> None:
    """Materialise a minimal readable ``kanban.db`` for ``slug`` under ``home``."""
    board_dir = home / "kanban" / "boards" / slug
    board_dir.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(board_dir / "kanban.db")
    try:
        con.executescript(_MINIMAL_BOARD_SCHEMA)
        con.commit()
    finally:
        con.close()


def _kanban_cfg(homes: list[Path], include: list[str]) -> Config:
    return Config.from_mapping(
        {
            "homes": [str(home) for home in homes],
            "boards": {"include": include},
            "kanban": {},
        }
    )


# ---------------------------------------------------------------------------
# (a) Builder determinism and the three known shapes
# ---------------------------------------------------------------------------


def test_builder_is_deterministic(tmp_path: Path) -> None:
    """Same (install_id, hostname, version) input yields an identical node_id string."""
    home = _home(tmp_path, "hermes", INSTALL_ID)
    first = node_id(home, hostname=HOST, version=VERSION)["value"]["node_id"]
    second = node_id(home, hostname=HOST, version=VERSION)["value"]["node_id"]
    assert first == second
    assert first == f"{INSTALL_ID}|{HOST}|{VERSION}"


def test_durable_shape_with_version(tmp_path: Path) -> None:
    home = _home(tmp_path, "hermes", INSTALL_ID)
    value = node_id(home, hostname=HOST, version=VERSION)["value"]
    assert value["node_id"] == f"{INSTALL_ID}|{HOST}|{VERSION}"
    assert value["node_id"].count("|") == 2


def test_durable_shape_with_noversion_sentinel(tmp_path: Path) -> None:
    home = _home(tmp_path, "hermes", INSTALL_ID)
    value = node_id(home, hostname=HOST)["value"]
    assert NO_VERSION == "noversion"
    assert value["node_id"] == f"{INSTALL_ID}|{HOST}|{NO_VERSION}"
    assert value["node_id"].count("|") == 2


def test_provisional_shape_is_two_segments(tmp_path: Path) -> None:
    home = _home(tmp_path, "hermes", None)
    value = node_id(home, hostname=HOST)["value"]
    assert value["node_id"] == f"{HOST}|{NO_VERSION}"
    assert value["node_id"].count("|") == 1


def test_uppercase_bom_install_id_normalizes_to_lowercase(tmp_path: Path) -> None:
    """The read path strips a BOM and lowercases; the key keeps the canonical form."""
    home = _home(tmp_path, "hermes", None)
    (home / INSTALL_ID_FILENAME).write_text(
        "\ufeff" + INSTALL_ID.upper() + "\r\n", encoding="utf-8"
    )
    assert read_install_id(home) == INSTALL_ID
    value = node_id(home, hostname=HOST)["value"]
    assert value["install_id"] == INSTALL_ID
    assert value["node_id"] == f"{INSTALL_ID}|{HOST}|{NO_VERSION}"


# ---------------------------------------------------------------------------
# (b) install_id semantics: installation-scoped, hostname is an attribute
# ---------------------------------------------------------------------------


def test_hostname_is_an_attribute_not_the_identity(tmp_path: Path) -> None:
    """One installation: hostname is published as an attribute and echoed in the key."""
    home = _home(tmp_path, "hermes", INSTALL_ID)
    one = node_id(home, hostname="host-a")["value"]
    two = node_id(home, hostname="host-b")["value"]
    assert one["install_id"] == two["install_id"] == INSTALL_ID
    assert one["hostname"] == "host-a"
    assert two["hostname"] == "host-b"
    assert one["node_id"] == f"{INSTALL_ID}|host-a|{NO_VERSION}"
    assert two["node_id"] == f"{INSTALL_ID}|host-b|{NO_VERSION}"
    assert one["node_id"] != two["node_id"]


def test_two_install_ids_on_one_hostname_are_distinct(tmp_path: Path) -> None:
    """Distinct install roots on the same hostname keep distinct node_ids."""
    home_a = _home(tmp_path, "a", INSTALL_ID)
    home_b = _home(tmp_path, "b", INSTALL_ID_B)
    value_a = node_id(home_a, hostname=HOST)["value"]
    value_b = node_id(home_b, hostname=HOST)["value"]
    assert value_a["hostname"] == value_b["hostname"] == HOST
    assert value_a["install_id"] == INSTALL_ID
    assert value_b["install_id"] == INSTALL_ID_B
    assert value_a["node_id"] != value_b["node_id"]


def test_clone_ambiguity_is_pinned_as_known_state(tmp_path: Path) -> None:
    """KNOWN AMBIGUITY (pinned, not fixed): install_id is per install ROOT, not per host.

    A copied HOME / cloned machine carries the *same* install_id. Two such homes that
    report the same hostname therefore build the *same* node_id: the key cannot tell
    them apart. FM-39 A1 freezes this so A2 can surface it as ``node_key`` +
    ``ambiguous``/provisional rather than silently merging. Do not "fix" it here.
    """
    clone_one = _home(tmp_path, "host-one", INSTALL_ID)
    clone_two = _home(tmp_path, "host-two", INSTALL_ID)
    value_one = node_id(clone_one, hostname=HOST)["value"]
    value_two = node_id(clone_two, hostname=HOST)["value"]
    assert value_one["install_id"] == value_two["install_id"] == INSTALL_ID
    assert value_one["node_id"] == value_two["node_id"] == f"{INSTALL_ID}|{HOST}|{NO_VERSION}"


# ---------------------------------------------------------------------------
# (c) Version-argument divergence: hazard pin for FM-39 D-A (Phase B only)
# ---------------------------------------------------------------------------


def test_version_argument_divergence_is_pinned(tmp_path: Path) -> None:
    """FM-39 D-A hazard pin: ``version`` in/out changes only the third segment.

    ``core/snapshot.py`` passes the live gateway ``code_sha`` while
    ``mcp_server/tools.py`` (boards/workers call sites) passes no version, so the same
    installation publishes two different ``node_id`` values. Both real outputs are
    recorded here as the current state. This is expected to change **only** in Phase B
    (owner-gated destructive change); a failure here means D-A was exercised.
    """
    home = _home(tmp_path, "hermes", INSTALL_ID)
    with_version = node_id(home, hostname=HOST, version=VERSION)["value"]
    without_version = node_id(home, hostname=HOST)["value"]
    assert with_version["node_id"] == f"{INSTALL_ID}|{HOST}|{VERSION}"
    assert without_version["node_id"] == f"{INSTALL_ID}|{HOST}|{NO_VERSION}"
    assert with_version["node_id"] != without_version["node_id"]
    assert with_version["install_id"] == without_version["install_id"] == INSTALL_ID
    # Only the version (third) segment differs.
    assert with_version["node_id"].split("|")[:2] == without_version["node_id"].split("|")[:2]


# ---------------------------------------------------------------------------
# (d) Exact attribute component set
# ---------------------------------------------------------------------------


def test_identity_value_component_set(tmp_path: Path) -> None:
    """The published value carries exactly these attributes; node_id uses 3 segments.

    FM-39 Phase A is additive: the six legacy components keep their values, and the
    identity contract adds ``node_key``/``node_key_scope``/``home_rel`` plus the
    ``version_segment``/``provisional``/``ambiguous`` attributes.
    """
    home = _home(tmp_path, "hermes", INSTALL_ID)
    value = node_id(home, hostname=HOST, version=VERSION)["value"]
    legacy = {
        "install_id",
        "hostname",
        "version",
        "node_id",
        "durable",
        "reason",
    }
    assert legacy <= set(value)
    assert set(value) == legacy | {
        "node_key",
        "node_key_scope",
        "home_rel",
        "version_segment",
        "provisional",
        "ambiguous",
    }
    assert value["install_id"] == INSTALL_ID
    assert value["hostname"] == HOST
    assert value["version"] == VERSION
    install, host, version = value["node_id"].split("|")
    assert (install, host, version) == (INSTALL_ID, HOST, VERSION)


# ---------------------------------------------------------------------------
# (e) Home / board namespace: board name is NOT part of identity
# ---------------------------------------------------------------------------


def test_board_name_is_not_part_of_identity(tmp_path: Path) -> None:
    """Two boards under one home share the home identity; a board name never keys it."""
    home = _home(tmp_path, "home", INSTALL_ID)
    _write_board(home, "shared")
    _write_board(home, "other")
    cfg = _kanban_cfg([home], ["shared", "other"])
    payload = kanban_boards_document(cfg, tmp_root=tmp_path / "scratch")
    rows = payload["value"]["boards"]
    assert {row["board"] for row in rows} == {"shared", "other"}
    expected = f"{INSTALL_ID}|{REAL_HOST}|{NO_VERSION}"
    assert {row["host"]["node_id"] for row in rows} == {expected}


def test_same_board_name_under_two_homes_keeps_distinct_identity(tmp_path: Path) -> None:
    """One board name, two homes -> two identities; workers does not merge them."""
    home_a = _home(tmp_path, "home-a", INSTALL_ID)
    home_b = _home(tmp_path, "home-b", INSTALL_ID_B)
    _write_board(home_a, "shared")
    _write_board(home_b, "shared")
    cfg = _kanban_cfg([home_a, home_b], ["shared"])
    payload = kanban_workers_document(cfg, board="shared", tmp_root=tmp_path / "scratch")
    entries = payload["value"]["boards"]
    assert len(entries) == 2
    assert {entry["board"] for entry in entries} == {"shared"}
    assert {entry["home"] for entry in entries} == {str(home_a), str(home_b)}
    assert {entry["host"]["node_id"] for entry in entries} == {
        f"{INSTALL_ID}|{REAL_HOST}|{NO_VERSION}",
        f"{INSTALL_ID_B}|{REAL_HOST}|{NO_VERSION}",
    }


# ---------------------------------------------------------------------------
# (f) Legacy compatibility surfaces: pinned byte values are unchanged
# ---------------------------------------------------------------------------


def test_snapshot_emits_pinned_legacy_node_id(home: Path, tmp_path: Path) -> None:
    """``snapshot.py`` keeps ``install|host|live-code-sha`` (the only version-bearing path)."""
    cfg = Config.from_mapping(
        {
            "homes": [str(home)],
            "boards": {"include": ["*"]},
            "sessions": {"allow_profiles": ["default", "maint", "chief"]},
        }
    )
    snap = collect_local(cfg, tmp_root=tmp_path / "scratch")
    assert isinstance(snap, NodeSnapshot)
    value = snap.node["value"]
    assert value["node_id"] == f"{INSTALL_ID}|{REAL_HOST}|{FIXTURE_CODE_SHA}"
    assert value["install_id"] == INSTALL_ID
    assert value["hostname"] == REAL_HOST
    assert value["version"] == FIXTURE_CODE_SHA


def test_fleet_boards_emits_pinned_legacy_node_id(tmp_path: Path) -> None:
    """``fleet_boards`` keeps the ``install|host|noversion`` legacy value unchanged."""
    home = _home(tmp_path, "home", INSTALL_ID)
    _write_board(home, "shared")
    cfg = _kanban_cfg([home], ["shared"])
    payload = kanban_boards_document(cfg, tmp_root=tmp_path / "scratch")
    row = payload["value"]["boards"][0]
    assert row["board"] == "shared"
    assert row["host"]["node_id"] == f"{INSTALL_ID}|{REAL_HOST}|{NO_VERSION}"
    assert row["host"]["install_id"] == INSTALL_ID
    assert row["host"]["hostname"] == REAL_HOST
    assert row["host"]["durable"] is True


def test_fleet_workers_emits_pinned_legacy_node_id(tmp_path: Path) -> None:
    """``fleet_workers`` keeps the ``install|host|noversion`` legacy value unchanged."""
    home = _home(tmp_path, "home", INSTALL_ID)
    _write_board(home, "shared")
    cfg = _kanban_cfg([home], ["shared"])
    payload = kanban_workers_document(cfg, board="shared", tmp_root=tmp_path / "scratch")
    entry = payload["value"]["boards"][0]
    assert entry["host"]["node_id"] == f"{INSTALL_ID}|{REAL_HOST}|{NO_VERSION}"


# ---------------------------------------------------------------------------
# (g) Missing / empty / malformed install_id: provisional answer, as-is
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "content",
    [None, "", "abc", INSTALL_ID[:-1], INSTALL_ID + "0", "z" * 32],
    ids=["absent", "empty", "short", "one-short", "one-long", "non-hex"],
)
def test_missing_or_malformed_install_id_is_provisional(
    tmp_path: Path, content: str | None
) -> None:
    """No valid install id => provisional, non-durable, ``E_NOT_FOUND``; never minted."""
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    if content is not None:
        (home / INSTALL_ID_FILENAME).write_text(content, encoding="utf-8")

    assert read_install_id(home) is None
    payload = node_id(home, hostname=HOST)
    value = payload["value"]
    assert payload["state"] == "unknown"
    assert payload["code"] == "E_NOT_FOUND"
    assert payload["reason"] == MISSING_INSTALL_ID_REASON
    assert value["node_id"] == f"{HOST}|{NO_VERSION}"
    assert value["install_id"] is None
    assert value["version"] is None
    assert value["durable"] is False
