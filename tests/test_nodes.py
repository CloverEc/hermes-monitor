"""Node identity tests (DESIGN §3.1)."""

from __future__ import annotations

from pathlib import Path

from hermes_fleetwatch.core import ENVELOPE_STATES
from hermes_fleetwatch.core.nodes import (
    INSTALL_ID_FILENAME,
    MISSING_INSTALL_ID_REASON,
    NO_VERSION,
    node_id,
    read_install_id,
)
from tests.fixtures import INSTALL_ID


def _home(tmp_path: Path, content: str | None) -> Path:
    home = tmp_path / "hermes"
    home.mkdir(parents=True, exist_ok=True)
    install_id = home / INSTALL_ID_FILENAME
    if install_id.exists():
        install_id.unlink()
    if content is not None:
        install_id.write_text(content, encoding="utf-8")
    return home


def test_read_install_id_valid(tmp_path: Path) -> None:
    home = _home(tmp_path, INSTALL_ID + "\n")
    assert read_install_id(home) == INSTALL_ID


def test_read_install_id_missing(tmp_path: Path) -> None:
    assert read_install_id(_home(tmp_path, None)) is None


def test_read_install_id_wrong_length(tmp_path: Path) -> None:
    for content in ("", "abc", INSTALL_ID + "0", INSTALL_ID[:-1]):
        home = _home(tmp_path / content, content)
        assert read_install_id(home) is None


def test_read_install_id_non_hex(tmp_path: Path) -> None:
    assert read_install_id(_home(tmp_path, "z" * 32)) is None


def test_read_install_id_uppercase_and_bom(tmp_path: Path) -> None:
    home = _home(tmp_path, "\ufeff" + INSTALL_ID.upper() + "\r\n")
    assert read_install_id(home) == INSTALL_ID


def test_node_id_durable(tmp_path: Path) -> None:
    payload = node_id(_home(tmp_path, INSTALL_ID), hostname="thinkpad")
    assert payload["state"] in ENVELOPE_STATES
    assert payload["state"] == "ok"
    assert payload["code"] is None
    assert payload["reason"] == ""
    value = payload["value"]
    assert value["node_id"] == f"{INSTALL_ID}|thinkpad|{NO_VERSION}"
    assert value["install_id"] == INSTALL_ID
    assert value["hostname"] == "thinkpad"
    assert value["version"] is None
    assert value["durable"] is True


def test_node_id_with_version(tmp_path: Path) -> None:
    payload = node_id(_home(tmp_path, INSTALL_ID), hostname="h", version="0.23.6")
    assert payload["value"]["node_id"] == f"{INSTALL_ID}|h|0.23.6"
    assert payload["value"]["version"] == "0.23.6"


def test_node_id_missing_is_unknown_and_non_durable(tmp_path: Path) -> None:
    payload = node_id(_home(tmp_path, None), hostname="thinkpad")
    assert payload["state"] == "unknown"
    assert payload["reason"] == MISSING_INSTALL_ID_REASON
    assert payload["value"]["node_id"] == f"thinkpad|{NO_VERSION}"
    assert payload["value"]["install_id"] is None
    assert payload["value"]["durable"] is False


def test_node_id_source_points_at_install_id_file(tmp_path: Path) -> None:
    home = _home(tmp_path, INSTALL_ID)
    payload = node_id(home, hostname="h")
    assert payload["source"].endswith(INSTALL_ID_FILENAME)
    assert payload["signal"] == "node.identity"


def test_node_id_uses_real_hostname_by_default(tmp_path: Path) -> None:
    payload = node_id(_home(tmp_path, INSTALL_ID))
    host = payload["value"]["hostname"]
    assert isinstance(host, str) and host
    assert payload["value"]["node_id"] == f"{INSTALL_ID}|{host}|{NO_VERSION}"
