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
    return Config.from_mapping({"homes": [str(home)], "boards": {"include": ["*"]}})


@pytest.fixture()
def seeded_dead_pid(home: Path) -> int:
    """The pid the fixture wrote into profiles/maint/gateway.lock (already reaped)."""
    return dead_lock_pid(home)
