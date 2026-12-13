"""Smoke tests: version, envelope contract (DESIGN §3.2/§3.3), entry points, zipapp."""

from __future__ import annotations

import json
import subprocess
import sys
import textwrap
import zipfile
from pathlib import Path

import pytest

import hermes_fleetwatch
from hermes_fleetwatch.core import (
    ENVELOPE_STATES,
    ERROR_CODES,
    ERROR_STATES,
    envelope,
    legal_states,
)
from hermes_fleetwatch.shim import _envelope as shim_envelope

REPO_ROOT = Path(__file__).resolve().parents[1]

#: Key set required by DESIGN §3.2; envelopes may gain keys, never lose these.
REQUIRED_ENVELOPE_KEYS = {
    "signal",
    "value",
    "source",
    "read_at",
    "staleness_s",
    "schema_version",
    "state",
    "reason",
    "code",
}

EXPECTED_STATES = ("ok", "stale", "unreachable", "empty", "unknown")
EXPECTED_ERROR_CODES = (
    "E_TRANSPORT_TIMEOUT",
    "E_TRANSPORT_REFUSED",
    "E_AUTH_DENIED",
    "E_SCHEMA_MISMATCH",
    "E_LOCK_ABSENT_RO_FAIL",
    "E_PARSE",
    "E_NOT_FOUND",
    # FM-32a.4.1: an allowlisted board whose database exists but cannot be read. Registered
    # next to ``E_NOT_FOUND`` because the two are the "absent" and "unreadable" halves of the
    # same question and must stay visible side by side.
    "E_UNAVAILABLE",
    "E_PLATFORM_UNSUPPORTED",
    "E_PID_REUSED",
    "E_STALE_BUDGET",
    "E_JOURNAL_FULL",
    "E_PARTIAL_NODE",
    # M3a additions (DESIGN §5.9): §3.3's table predates profile-scoped history reads.
    "E_FORBIDDEN",
    "E_CURSOR_INVALID",
    # FM-44 (DESIGN §5.9 rule 7): content continuation. A stale token and a withheld tool
    # body are different answers from truncated, budget-clamped and denied.
    "E_CONTENT_STALE",
    "E_CONTENT_WITHHELD",
    # F1 review fix: metadata alone fills the payload budget, so no chunk fits. Distinct
    # from stale (restart), withheld (nothing releasable) and completion (nothing left).
    "E_CONTENT_BUDGET_TRUNCATED",
    # M3.1b additions (DESIGN §6.5.4): envelope-legal codes for the derived layer.
    "E_HOST_UNREACHABLE",
    "E_GATEWAY_UNKNOWN",
    "E_GATEWAY_PID_AMBIGUOUS",
    "E_VERSION_UNAVAILABLE",
    "E_VERSION_STALE",
    "E_ACTIVITY_UNAVAILABLE",
    "E_LAST_ACTIVITY_UNAVAILABLE",
    "E_GOAL_CLOCK_MISSING",
    "E_LOOP_CLOCK_MISSING",
    "E_GOAL_SECTION_UNREADABLE",
    "E_LOOP_SECTION_UNREADABLE",
    "E_TASK_INDEX_UNREADABLE",
    "E_AGENT_EVIDENCE_INSUFFICIENT",
    # §6.5.4 code, defined in the design table; first registered in the runtime taxonomy
    # by M3.4a (it was never in ``core/__init__.py`` at the base commit).
    "E_AGENT_LIMIT_TRUNCATED",
    # §6.6.8 code: the limits read succeeded and established that no durable source exists,
    # so it is an ``unknown``-state code, not a defect. Registered by M3.4b.
    "E_LIMITS_NOT_OBSERVABLE",
    # M3.2 additions (DESIGN §6.7.4): kanban read API. Disabled and ambiguous scope are
    # contract states; a byte-budget trim annotates a successful read.
    "E_KANBAN_DISABLED",
    "E_KANBAN_LIMIT_TRUNCATED",
    "E_KANBAN_SCOPE_AMBIGUOUS",
)

#: DESIGN §3.3 (state -> the code a coded state must carry in these tests).
CODED_STATES = {"stale": "E_STALE_BUDGET", "unreachable": "E_NOT_FOUND", "unknown": "E_PARSE"}


def test_version() -> None:
    assert hermes_fleetwatch.__version__ == "0.0.1"


def test_state_vocabulary_matches_design() -> None:
    assert ENVELOPE_STATES == EXPECTED_STATES


def test_error_codes_match_design() -> None:
    assert ERROR_CODES == EXPECTED_ERROR_CODES


@pytest.mark.parametrize("state", EXPECTED_STATES)
def test_envelope_accepts_every_state(state: str) -> None:
    payload = envelope(
        signal="test",
        state=state,
        source="/tmp/x",
        reason="r",
        read_at=1,
        code=CODED_STATES.get(state),
    )
    assert payload["state"] == state
    assert REQUIRED_ENVELOPE_KEYS <= set(payload)
    assert payload["read_at"] == 1
    assert payload["staleness_s"] == 0
    assert payload["schema_version"] == 1


@pytest.mark.parametrize(
    ("code", "state"), [(code, states[0]) for code, states in ERROR_STATES.items()]
)
def test_envelope_accepts_every_error_code(code: str, state: str) -> None:
    payload = envelope(signal="test", state=state, reason="r", code=code)
    assert payload["code"] == code
    assert payload["state"] == state


@pytest.mark.parametrize(
    ("state", "code"),
    [
        ("unreachable", "E_PARSE"),
        ("unreachable", "E_PLATFORM_UNSUPPORTED"),
        ("unknown", "E_AUTH_DENIED"),
        ("ok", "E_STALE_BUDGET"),
        ("stale", "E_PARSE"),
        ("empty", "E_NOT_FOUND"),
        ("empty", "E_PARSE"),
        ("unknown", None),
        ("unreachable", None),
        ("stale", None),
        ("bogus", None),
        ("unknown", "E_NOPE"),
    ],
)
def test_envelope_rejects_illegal_pairs(state: str, code: str | None) -> None:
    """The §3.3 matrix is enforced, not just documented (RV-M1 R-B2-2)."""
    with pytest.raises(ValueError):
        envelope(signal="test", state=state, reason="r", code=code)


def test_legal_states_helper() -> None:
    assert legal_states(None) == ENVELOPE_STATES
    assert legal_states("E_NOT_FOUND") == ("unreachable", "unknown")  # §3.1 install_id
    assert legal_states("E_PARSE") == ("unknown",)
    assert legal_states("E_JOURNAL_FULL") == ("ok",)


def test_envelope_defaults() -> None:
    payload = envelope("sig", code="E_PARSE")
    assert payload["value"] is None
    assert payload["source"] == ""
    assert payload["reason"] == ""
    assert payload["code"] == "E_PARSE"
    assert payload["state"] == "unknown"
    assert isinstance(payload["read_at"], int) and payload["read_at"] > 0


def test_envelope_rejects_unknown_state_and_code() -> None:
    with pytest.raises(ValueError):
        envelope("sig", state="broken")
    with pytest.raises(ValueError):
        envelope("sig", state="unreachable", code="E_NOT_A_CODE")


def test_empty_is_distinct_from_unreachable() -> None:
    empty = envelope("kanban.boards", value=[], state="empty", reason="read ok, zero rows")
    unreachable = envelope(
        "kanban.boards", state="unreachable", reason="db missing", code="E_NOT_FOUND"
    )
    assert empty["value"] == []
    assert unreachable["value"] is None
    assert empty["state"] != unreachable["state"]


def test_shim_envelope_shape_matches_core() -> None:
    # shim.py cannot import the package inside a zipapp, so its envelope is a local copy;
    # this keeps the copies from drifting.
    shim_payload = shim_envelope("shim", "unknown", "reason", "E_PARTIAL_NODE")
    core_payload = envelope("shim", state="unknown", reason="reason", code="E_PARTIAL_NODE")
    assert set(shim_payload) == set(core_payload)
    assert shim_payload["schema_version"] == core_payload["schema_version"] == 1


def test_cli_refuses_without_homes(capsys: pytest.CaptureFixture[str]) -> None:
    from hermes_fleetwatch.__main__ import main as cli_main

    assert cli_main([]) == 4
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "--homes" in captured.err
    assert "a subcommand is required" in captured.err


def test_mcp_console_script_fails_actionably_without_the_extra() -> None:
    """Base installs must get an install hint, not a traceback or a fake healthy server.

    The ``mcp`` extra is optional (§6.2): core, CLI and plugin stay stdlib-only, so the
    entry point has to degrade by itself. ``sys.meta_path`` is blocked rather than relying on
    the CI environment happening to lack the SDK, because the MCP job *does* install it.
    """
    blocker = textwrap.dedent(
        """
        import sys
        from importlib.abc import MetaPathFinder

        class BlockMcp(MetaPathFinder):
            def find_spec(self, name, path=None, target=None):
                if name == "mcp" or name.startswith("mcp."):
                    raise ImportError("mcp is not installed")
                return None

        sys.meta_path.insert(0, BlockMcp())
        from hermes_fleetwatch.mcp_server import EXIT_MISSING_EXTRA, main

        sys.exit(main(["--homes", "."]))
        """
    )
    run = subprocess.run(
        [sys.executable, "-c", blocker],
        capture_output=True,
        text=True,
        check=False,
        cwd=str(REPO_ROOT),
        timeout=120,
    )
    assert run.returncode == 4, run.stderr
    assert "hermes-fleetwatch-mcp" in run.stderr
    assert "[mcp]" in run.stderr


def test_zipapp_builds_and_runs(tmp_path: Path) -> None:
    target = tmp_path / "fleetwatch.pyz"
    build = subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / "build_pyz.py"), str(target)],
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    assert build.returncode == 0, build.stderr
    assert target.is_file()

    # The archive entry point must be shim:main, not the package __main__ (console CLI).
    with zipfile.ZipFile(target) as archive:
        names = set(archive.namelist())
    assert "__main__.py" in names  # generated by zipapp from -m equivalent
    assert "shim.py" in names
    assert "hermes_fleetwatch/__main__.py" not in names

    run = subprocess.run(
        [sys.executable, str(target), "--json"],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert run.returncode == 0, run.stderr
    payload = json.loads(run.stdout)
    assert payload["signal"] == "shim"
    assert payload["state"] == "unknown"
    assert payload["schema_version"] == 1
    assert REQUIRED_ENVELOPE_KEYS <= set(payload)
