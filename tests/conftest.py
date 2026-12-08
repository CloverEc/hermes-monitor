"""Shared fixtures for the fleetwatch test suite."""

from __future__ import annotations

from pathlib import Path

import pytest

from hermes_fleetwatch.core.config import Config
from tests.fixtures import build_hermes_home


@pytest.fixture()
def home(tmp_path: Path) -> Path:
    """Synthetic HERMES_HOME rooted inside the test's temporary directory."""
    return build_hermes_home(tmp_path)


@pytest.fixture()
def cfg(home: Path) -> Config:
    return Config.from_mapping({"homes": [str(home)], "boards": {"include": ["*"]}})
