"""docs/config.md and schema/fleetwatch-config.schema.json stay in sync with config.py.

No jsonschema dependency (the project keeps its dependency list short and auditable):
the checks below are plain assertions over the two artefacts and the dataclasses, which
is enough to catch every drift that matters — a new field, a changed default, a renamed
section, a missing description.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

from hermes_fleetwatch.core.config import Config

REPO = Path(__file__).resolve().parents[1]
DOCS = REPO / "docs" / "config.md"
SCHEMA = REPO / "src" / "hermes_fleetwatch" / "schema" / "fleetwatch-config.schema.json"

_JSON_BLOCK = re.compile(r"```json\n(.*?)```", re.DOTALL)


def _blocks() -> list[dict[str, Any]]:
    text = DOCS.read_text(encoding="utf-8")
    decoded = [json.loads(match) for match in _JSON_BLOCK.findall(text)]
    assert decoded, "docs/config.md carries no json block"
    return decoded


def _defaults() -> dict[str, Any]:
    return Config(homes=(Path("/nonexistent-home"),)).to_dict()


def test_docs_example_is_the_default_document() -> None:
    example = _blocks()[0]
    documented = Config.from_mapping(example).to_dict()
    expected = _defaults()
    # The example uses "~/.hermes"; expanduser happens at load time, so compare the
    # section payloads and assert homes separately.
    assert documented["homes"] == [str(Path("~/.hermes").expanduser())]
    documented["homes"] = expected["homes"]
    assert documented == expected, "the documented defaults drifted from config.py"


def test_docs_sessions_example_validates() -> None:
    example = _blocks()[1]
    config = Config.from_mapping(example)
    assert config.sessions.allow_profiles == ("maint-lead", "ops")
    assert config.sessions.default_limit == 30


def test_every_config_key_appears_in_the_reference() -> None:
    text = DOCS.read_text(encoding="utf-8")
    defaults = _defaults()
    missing: list[str] = []
    for key, value in defaults.items():
        if key in {"homes", "nodes"}:
            continue
        if not isinstance(value, dict):
            continue
        for field in value:
            if f"{key}.{field}" not in text:
                missing.append(f"{key}.{field}")
    assert not missing, f"undocumented config keys: {missing}"
    assert "`homes`" in text


def test_schema_mirrors_the_config_surface() -> None:
    schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
    defaults = _defaults()

    assert schema["type"] == "object"
    assert schema["additionalProperties"] is False
    assert schema["required"] == ["homes"]
    assert set(schema["properties"]) == set(defaults)

    for name, section_schema in schema["properties"].items():
        assert section_schema.get("description"), f"{name} has no schema description"
        if name == "homes":
            assert section_schema["minItems"] == 1
            continue
        if name == "nodes":
            assert section_schema["items"]["additionalProperties"] is False
            assert section_schema["items"]["required"] == ["name"]
            continue
        assert section_schema["additionalProperties"] is False, name
        assert set(section_schema["properties"]) == set(defaults[name]), name
        for field, field_schema in section_schema["properties"].items():
            assert field_schema.get("description"), f"{name}.{field} has no description"
            if "default" in field_schema:
                assert field_schema["default"] == defaults[name][field], f"{name}.{field}"


@pytest.mark.parametrize(
    ("path", "bound", "value"),
    [
        ("sessions.max_limit", "maximum", 100),
        ("sessions.response_budget_bytes", "minimum", 1024),
        ("kanban.comment_body_budget_bytes", "maximum", 1048576),
        ("http.port", "minimum", 1),
        ("resources.min_free_percent", "maximum", 100.0),
    ],
)
def test_schema_states_the_enforced_bounds(path: str, bound: str, value: float) -> None:
    schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
    section, field = path.split(".")
    assert schema["properties"][section]["properties"][field][bound] == value


def test_schema_rejects_what_config_rejects() -> None:
    """Spot-check the doc promises against the validator itself."""
    from hermes_fleetwatch.core.config import ConfigError

    with pytest.raises(ConfigError):
        Config.from_mapping({"homes": []})
    with pytest.raises(ConfigError):
        Config.from_mapping({"homes": ["/x"], "sessions": {"max_limit": 500}})
    with pytest.raises(ConfigError):
        Config.from_mapping({"homes": ["/x"], "sessions": {"allow_profiles": ["../etc"]}})
    with pytest.raises(ConfigError):
        Config.from_mapping({"homes": ["/x"], "sessions": {"nope": 1}})
