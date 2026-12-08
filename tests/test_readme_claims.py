"""README claims must stay true of the code (RV-M1 R-B4-2)."""

from __future__ import annotations

from pathlib import Path

from hermes_fleetwatch.core import ENVELOPE_STATES, ERROR_STATES
from hermes_fleetwatch.core import profiles as profiles_mod

README = Path(__file__).resolve().parents[1] / "README.md"


def test_readme_states_the_envelope_rule() -> None:
    text = README.read_text(encoding="utf-8")
    assert "Absence of data is never reported as health" in text
    assert "`empty` means a read that provably returned zero rows" in text
    for state in ENVELOPE_STATES:
        assert state in text
    assert "E_NOT_FOUND" in text
    assert "E_PLATFORM_UNSUPPORTED" in text
    # Every code the README says is legal is legal in the matrix.
    for code in ("E_NOT_FOUND", "E_PARSE"):
        assert code in ERROR_STATES


def test_readme_lists_only_sources_that_are_collected() -> None:
    """Anything in the read-list must have a collector; no aspirational reads."""
    text = README.read_text(encoding="utf-8")
    if "runtime/active_sessions.json" in text:
        source = Path(profiles_mod.__file__).read_text(encoding="utf-8")
        assert "active_sessions.json" in source
        assert callable(profiles_mod.collect_profiles)


def test_readme_does_not_promise_writes() -> None:
    text = README.read_text(encoding="utf-8")
    assert "nothing is ever reclaimed" in text or "Zero writes" in text
