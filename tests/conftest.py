"""Shared fixtures for the fleetwatch test suite."""

from __future__ import annotations

from pathlib import Path

import pytest

from hermes_fleetwatch.core.config import Config
from tests.fixtures import build_hermes_home, dead_lock_pid


@pytest.fixture()
def home(tmp_path: Path) -> Path:
    """Synthetic HERMES_HOME rooted inside the test's temporary directory."""
    return build_hermes_home(tmp_path)


@pytest.fixture()
def cfg(home: Path) -> Config:
    return Config.from_mapping(
        {
            "homes": [str(home)],
            "boards": {"include": ["*"]},
            # QA-001: the fixture home ships ``profiles/maint`` and ``profiles/chief``;
            # an empty allowlist is deny-all, so profile-scoped tests must name them.
            # ``"default"`` is the literal name for the host-level ``state.db``/``cron``
            # rows the fixtures seed at the root, so they stay in scope here.
            "sessions": {"allow_profiles": ["default", "maint", "chief"]},
        }
    )


@pytest.fixture()
def seeded_dead_pid(home: Path) -> int:
    """The pid the fixture wrote into profiles/maint/gateway.lock (already reaped)."""
    return dead_lock_pid(home)
