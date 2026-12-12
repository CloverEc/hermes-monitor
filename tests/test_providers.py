"""M3.4b (DESIGN §6.6.4/§6.6.7): fleet_providers and fleet_provider_limits.

Every test builds its own HERMES_HOME under ``tmp_path``; no real ``~/.hermes`` file is
opened and no test ever needs a credential. The configs below deliberately contain a
credential-shaped key with a sentinel value so a leak fails the suite loudly.
"""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from hermes_fleetwatch.core import ERROR_STATES, envelope
from hermes_fleetwatch.core.config import RedactionCfg, SessionsCfg
from hermes_fleetwatch.core.providers import (
    LIMIT_FIELDS,
    LIMITS_DEFAULT_LIMIT,
    LIMITS_MAX_LIMIT,
    PROVIDERS_DEFAULT_LIMIT,
    PROVIDERS_MAX_LIMIT,
    ProvidersApi,
    fleet_provider_limits,
    fleet_providers,
    read_config_view,
)
from hermes_fleetwatch.core.redact import REDACTED

USAGE_DDL = """
CREATE TABLE session_model_usage (
    session_id TEXT NOT NULL,
    model TEXT NOT NULL,
    billing_provider TEXT NOT NULL DEFAULT '',
    billing_base_url TEXT NOT NULL DEFAULT '',
    billing_mode TEXT NOT NULL DEFAULT '',
    task TEXT NOT NULL DEFAULT '',
    api_call_count INTEGER NOT NULL DEFAULT 0,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cache_read_tokens INTEGER NOT NULL DEFAULT 0,
    cache_write_tokens INTEGER NOT NULL DEFAULT 0,
    reasoning_tokens INTEGER NOT NULL DEFAULT 0,
    estimated_cost_usd REAL NOT NULL DEFAULT 0,
    actual_cost_usd REAL,
    cost_status TEXT NULL,
    cost_source TEXT NULL,
    first_seen REAL NULL,
    last_seen REAL NULL,
    PRIMARY KEY (session_id, model, billing_provider, billing_base_url, billing_mode, task)
);
"""

SESSIONS_DDL = """
CREATE TABLE sessions (
    id TEXT PRIMARY KEY,
    parent_session_id TEXT,
    profile_name TEXT,
    started_at REAL,
    ended_at REAL,
    end_reason TEXT,
    archived INTEGER,
    last_activity_at REAL,
    model TEXT,
    source TEXT,
    billing_provider TEXT,
    billing_mode TEXT,
    message_count INTEGER,
    tool_call_count INTEGER,
    api_call_count INTEGER,
    input_tokens INTEGER,
    output_tokens INTEGER,
    cache_read_tokens INTEGER,
    cache_write_tokens INTEGER,
    reasoning_tokens INTEGER,
    pricing_version TEXT
);
"""

NOW = 1_767_000_000
SENTINEL = "sk-live-DO-NOT-ECHO-4f2a9c"

CONFIG = f"""\
model:
  default: gpt-5
  provider: openai
  base_url: https://api.openai.com/v1
providers:
  ollama:
    api: ollama
    base_url: http://user:hunter2@127.0.0.1:11434/v1?trace=1
    api_key: {SENTINEL}
    models:
      - llama3
      - qwen3
  openai:
    default_model: gpt-5
    api_key: {SENTINEL}
delegation:
  backends:
    model_map:
      options:
        - name: coder
          provider: ollama
          model: qwen3
          reasoning_effort: high
      default: coder
gateway:
  providers:
    leaked:
      api_key: {SENTINEL}
"""


def _write_config(path: Path, text: str = CONFIG) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _usage_row(
    session_id: str,
    *,
    provider: str = "openai",
    model: str = "gpt-5",
    mode: str = "pay_per_token",
    calls: int = 1,
    source: str | None = "provider_reported",
    last_seen: float = NOW - 60,
) -> tuple[Any, ...]:
    return (
        session_id,
        model,
        provider,
        "",
        mode,
        "",
        calls,
        100,
        10,
        0,
        0,
        0,
        0.0,
        None,
        "estimated" if source == "provider_reported" else "unknown",
        source,
        last_seen - 30,
        last_seen,
    )


def _write_db(path: Path, *, usage: list[tuple[Any, ...]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)
    conn = sqlite3.connect(path)
    try:
        conn.executescript(USAGE_DDL + SESSIONS_DDL)
        conn.executemany(
            "INSERT INTO session_model_usage VALUES (" + ",".join("?" * 18) + ")", usage
        )
        conn.commit()
    finally:
        conn.close()


@pytest.fixture()
def home(tmp_path: Path) -> Path:
    root = tmp_path / "hermes"
    _write_config(root / "config.yaml")
    _write_db(
        root / "state.db",
        usage=[
            _usage_row("d1", calls=2),
            _usage_row("d2", provider="ollama", model="qwen3", mode="subscription_included"),
        ],
    )
    _write_config(
        root / "profiles" / "alpha" / "config.yaml",
        """\
model:
  provider: openai
providers:
  ollama:
    api: ollama
    base_url: http://localhost:11434
""",
    )
    _write_db(root / "profiles" / "alpha" / "state.db", usage=[_usage_row("a1", calls=4)])
    # Present but NOT in the allowlist: must contribute neither rows nor observed data.
    _write_config(
        root / "profiles" / "beta" / "config.yaml",
        """\
model:
  provider: secret-provider
providers:
  secret-provider:
    api: secret-provider
""",
    )
    _write_db(
        root / "profiles" / "beta" / "state.db",
        usage=[_usage_row("b1", provider="secret-provider", calls=99)],
    )
    return root


def _api(
    home: Path,
    allow: tuple[str, ...] = ("alpha",),
    *,
    redaction: Any = None,
    **kwargs: Any,
) -> ProvidersApi:
    return ProvidersApi(home, SessionsCfg(allow_profiles=allow, **kwargs), redaction=redaction)


def _payload(env: dict[str, Any]) -> dict[str, Any]:
    """Any state that carries the documented payload blocks (limits is always ``unknown``)."""
    assert env["state"] in {"ok", "empty", "unknown"}, env
    assert env["value"] is not None
    return env["value"]


# --- config reader -------------------------------------------------------------------


def test_config_reader_projects_only_authorised_sections(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    _write_config(path)
    view = read_config_view(path)
    assert view.exists is True and view.error is None
    assert view.model_provider == "openai"
    assert view.model_default == "gpt-5"
    assert [entry.name for entry in view.providers] == ["ollama", "openai"]
    ollama = view.providers[0]
    assert ollama.api == "ollama"
    assert ollama.models == ("llama3", "qwen3")
    # ``gateway.providers`` is a different top-level section: never parsed, never listed.
    assert "leaked" not in json.dumps(view.__dict__, default=str)
    assert [(route.role, route.provider, route.model) for route in view.routes] == [
        ("coder", "ollama", "qwen3")
    ]


def test_credential_shaped_keys_are_dropped_by_name_only(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    _write_config(path)
    view = read_config_view(path)
    assert SENTINEL not in json.dumps(view.__dict__, default=str)
    assert "providers.ollama.api_key" in view.dropped_keys
    assert "providers.openai.api_key" in view.dropped_keys


def test_missing_config_is_absent_not_unreadable(tmp_path: Path) -> None:
    view = read_config_view(tmp_path / "nope" / "config.yaml")
    assert view.exists is False
    assert view.error is None
    assert view.providers == ()


def test_unreadable_config_reports_a_class_not_a_path(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_bytes(b"\xff\xfe\x00bad")
    view = read_config_view(path)
    assert view.error is not None
    assert "config.yaml unreadable" in view.error
    assert str(tmp_path) not in view.error


# --- fleet_providers -----------------------------------------------------------------


def test_providers_are_config_rows_scoped_to_the_allowlist(home: Path) -> None:
    env = _api(home).providers(read_at=NOW)
    value = _payload(env)
    providers = value["providers"]
    assert value["filters"]["profiles"] == ["alpha"]
    assert {row["provider"] for row in providers} == {"openai", "ollama"}
    assert all(row["profile"] == "alpha" for row in providers)
    # ``default`` is outside the allowlist, so nothing from its wider config appears.
    assert "gpt-5" not in {row["model"] for row in providers}
    assert "secret-provider" not in json.dumps(value)


def test_providers_include_routes_by_default_and_can_omit_them(home: Path) -> None:
    rows = _payload(_api(home).providers(read_at=NOW))["providers"]
    assert [row["scope"] for row in rows] == ["profile", "provider_entry"]
    rows = _payload(_api(home).providers(include_routes=False, read_at=NOW))["providers"]
    assert all(row["scope"] != "route" for row in rows)


def test_route_rows_carry_role_model_and_provider(tmp_path: Path) -> None:
    root = tmp_path / "hermes"
    _write_config(root / "profiles" / "alpha" / "config.yaml", CONFIG)
    _write_db(root / "profiles" / "alpha" / "state.db", usage=[_usage_row("a1")])
    rows = _payload(_api(root).providers(read_at=NOW))["providers"]
    routes = [row for row in rows if row["scope"] == "route"]
    assert [(row["role"], row["provider"], row["model"]) for row in routes] == [
        ("coder", "ollama", "qwen3")
    ]
    assert routes[0]["default_model"] is None
    assert routes[0]["models"] is None


def test_scopes_cover_every_authorised_view(tmp_path: Path) -> None:
    root = tmp_path / "hermes"
    _write_config(root / "config.yaml", CONFIG)
    _write_db(root / "state.db", usage=[_usage_row("d1")])
    rows = _payload(_api(root, allow=("default",)).providers(read_at=NOW))["providers"]
    scopes = {row["scope"] for row in rows}
    assert scopes == {"global", "provider_entry", "route"}
    global_row = next(row for row in rows if row["scope"] == "global")
    assert global_row["profile"] is None
    assert global_row["model"] == "gpt-5"


def test_endpoint_is_reduced_to_host_and_port(home: Path) -> None:
    rows = _payload(_api(home).providers(read_at=NOW))["providers"]
    ollama = next(row for row in rows if row["provider"] == "ollama")
    assert ollama["endpoint_host"] == "localhost:11434"
    assert ollama["endpoint_is_loopback"] is True
    text = json.dumps(rows)
    assert "hunter2" not in text and "/v1" not in text and "trace=1" not in text


def test_remote_endpoint_is_not_loopback(tmp_path: Path) -> None:
    root = tmp_path / "hermes"
    _write_config(
        root / "profiles" / "alpha" / "config.yaml",
        "model:\n  provider: openai\n  base_url: https://api.openai.com/v1\n",
    )
    row = _payload(_api(root).providers(read_at=NOW))["providers"][0]
    assert row["endpoint_host"] == "api.openai.com"
    assert row["endpoint_is_loopback"] is False


def test_credential_shaped_values_never_reach_the_payload(tmp_path: Path) -> None:
    root = tmp_path / "hermes"
    _write_config(root / "profiles" / "alpha" / "config.yaml", CONFIG)
    _write_db(root / "profiles" / "alpha" / "state.db", usage=[_usage_row("a1")])
    env = _api(root).providers(read_at=NOW)
    assert SENTINEL not in json.dumps(env)


def test_auth_and_credential_facts_are_null_with_a_closed_reason(home: Path) -> None:
    rows = _payload(_api(home).providers(read_at=NOW))["providers"]
    for row in rows:
        assert row["auth_method"] is None
        assert row["credential_present"] is None
        assert row["why"]["auth_method"] == "NA_AUTH_NOT_OBSERVABLE"
        assert row["why"]["credential_present"] == "NA_CRED_NOT_OBSERVABLE"


def test_observed_usage_is_read_from_the_ledger_when_present(home: Path) -> None:
    rows = _payload(_api(home).providers(read_at=NOW))["providers"]
    openai = next(row for row in rows if row["provider"] == "openai")
    observed = openai["observed"]
    assert observed["api_calls"] == 4  # alpha's ledger only, not default's 2 or beta's 99
    assert observed["billing_modes"] == ["pay_per_token"]
    assert observed["models_seen"] == ["gpt-5"]
    assert observed["last_seen"] is not None
    assert openai["pricing"]["pricing_versions"] == []
    assert openai["why"].get("observed") is None


def test_unobserved_provider_is_null_not_zero(tmp_path: Path) -> None:
    root = tmp_path / "hermes"
    _write_config(
        root / "profiles" / "alpha" / "config.yaml",
        "providers:\n  never-used:\n    api: openai\n",
    )
    _write_db(root / "profiles" / "alpha" / "state.db", usage=[_usage_row("a1")])
    row = _payload(_api(root).providers(read_at=NOW))["providers"][0]
    assert row["observed"] is None
    assert row["why"]["observed"] == "NA_USAGE_NOT_COLLECTED"
    assert row["pricing"] is None
    assert row["why"]["pricing"] == "NA_COST_UNPRICED"


def test_provider_without_a_state_db_is_null_not_zero(tmp_path: Path) -> None:
    root = tmp_path / "hermes"
    _write_config(
        root / "profiles" / "alpha" / "config.yaml", "providers:\n  openai:\n    api: openai\n"
    )
    env = _api(root).providers(read_at=NOW)
    value = _payload(env)
    assert value["providers"][0]["observed"] is None
    assert env["state"] == "ok"
    assert env["excluded_sources"] == 1


def test_measured_zero_calls_is_zero_without_a_why(home: Path) -> None:
    root = home
    _write_db(
        root / "profiles" / "alpha" / "state.db",
        usage=[_usage_row("a0", calls=0)],
    )
    rows = _payload(_api(root).providers(read_at=NOW))["providers"]
    openai = next(row for row in rows if row["provider"] == "openai")
    assert openai["observed"]["api_calls"] == 0
    assert "observed" not in openai["why"]


def test_default_deny_when_the_allowlist_is_empty(home: Path) -> None:
    env = fleet_providers(home, cfg=SessionsCfg(allow_profiles=()), read_at=NOW)
    assert env["state"] == "unreachable"
    assert env["code"] == "E_NOT_FOUND"
    assert env["value"] is None


def test_out_of_scope_profile_is_indistinguishable_and_not_echoed(home: Path) -> None:
    env = _api(home).providers(profile="beta", read_at=NOW)
    ghost = _api(home).providers(profile="ghost", read_at=NOW)
    assert env == ghost  # denied and absent share one envelope (QA-001)
    assert env["state"] == "unreachable"
    assert env["code"] == "E_NOT_FOUND"
    assert "secret-provider" not in json.dumps(env)
    assert str(home) not in json.dumps(env)


def test_unknown_profile_name_is_rejected(home: Path) -> None:
    env = _api(home).providers(profile="../etc", read_at=NOW)
    assert env["code"] in {"E_NOT_FOUND", "E_BAD_ARGUMENT"}
    assert env["value"] is None


def test_provider_filter_is_exact(home: Path) -> None:
    rows = _payload(_api(home).providers(provider="ollama", read_at=NOW))["providers"]
    assert [row["provider"] for row in rows] == ["ollama"]


def test_include_routes_must_be_a_boolean(home: Path) -> None:
    env = _api(home).providers(include_routes="yes", read_at=NOW)  # type: ignore[arg-type]
    assert env["state"] == "unknown"
    assert env["value"] is None


def test_limit_defaults_and_clamps(home: Path) -> None:
    value = _payload(_api(home).providers(read_at=NOW))
    assert value["pagination"]["limit"] == PROVIDERS_DEFAULT_LIMIT == 200
    assert value["pagination"]["clamped"] is False
    env = _api(home).providers(limit=10_000, read_at=NOW)
    assert _payload(env)["pagination"]["limit"] == PROVIDERS_MAX_LIMIT == 500
    assert _payload(env)["pagination"]["clamped"] is True
    env = _api(home).providers(limit=0, read_at=NOW)
    assert env["value"] is None and env["state"] in {"unknown", "unreachable"}


def test_pagination_is_a_stable_keyset(home: Path) -> None:
    first = _payload(_api(home).providers(limit=1, read_at=NOW))
    assert first["pagination"]["count"] == 1
    assert first["pagination"]["has_more"] is True
    cursor = first["pagination"]["next_cursor"]
    assert cursor
    second = _payload(_api(home).providers(limit=1, cursor=cursor, read_at=NOW))
    assert second["providers"][0]["provider"] != first["providers"][0]["provider"]
    # A cursor is bound to its filters.
    env = _api(home).providers(limit=1, cursor=cursor, provider="ollama", read_at=NOW)
    assert env["code"] == "E_CURSOR_INVALID"


def test_cursor_is_invalidated_by_a_config_change(home: Path) -> None:
    env = _api(home).providers(limit=1, read_at=NOW)
    cursor = _payload(env)["pagination"]["next_cursor"]
    path = home / "profiles" / "alpha" / "config.yaml"
    os.utime(path, ns=(path.stat().st_atime_ns + 10**9, path.stat().st_mtime_ns + 10**9))
    env = _api(home).providers(limit=1, cursor=cursor, read_at=NOW)
    assert env["code"] == "E_CURSOR_INVALID"


def test_budget_truncation_never_splits_a_row(tmp_path: Path) -> None:
    root = tmp_path / "hermes"
    models = "\n".join(f"      - model-number-{index:03d}" for index in range(50))
    blocks = "\n".join(
        f"  vendor-{index}:\n    api: openai\n    models:\n{models}" for index in range(8)
    )
    _write_config(root / "profiles" / "alpha" / "config.yaml", f"providers:\n{blocks}\n")
    env = _api(root, response_budget_bytes=4096).providers(limit=500, read_at=NOW)
    assert env["code"] == "E_AGENT_LIMIT_TRUNCATED"
    value = env["value"]
    assert value["pagination"]["truncated"] is True
    assert value["pagination"]["has_more"] is True
    assert value["pagination"]["next_cursor"]
    for row in value["providers"]:
        assert row["scope"] == "provider_entry" and row["provider"]
    assert len(json.dumps(value)) <= 4096


def test_unreadable_config_yields_a_coded_row(tmp_path: Path) -> None:
    root = tmp_path / "hermes"
    path = root / "profiles" / "alpha" / "config.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\xff\xfe\x00bad")
    env = _api(root).providers(read_at=NOW)
    row = _payload(env)["providers"][0]
    assert row["profile"] == "alpha"
    assert row["why"]["provider"] == "NA_CONFIG_UNREADABLE"
    assert row["observed"] is None


def test_providers_is_read_only(home: Path) -> None:
    before = (home / "profiles" / "alpha" / "state.db").stat().st_mtime_ns
    _api(home).providers(read_at=NOW)
    assert (home / "profiles" / "alpha" / "state.db").stat().st_mtime_ns == before


def test_no_query_names_a_sensitive_column() -> None:
    import hermes_fleetwatch.core.providers as providers_module

    source = Path(providers_module.__file__).read_text(encoding="utf-8")
    sql = "\n".join(
        line for line in source.splitlines() if "SELECT" in line or "FROM " in line
    ).lower()
    for forbidden in ("api_key", "auth_json", "token", "secret", "password"):
        assert forbidden not in sql


# --- fleet_provider_limits -----------------------------------------------------------


def test_limits_are_declared_unavailable(home: Path) -> None:
    env = _api(home).limits(read_at=NOW)
    assert env["state"] == "unknown"
    assert env["code"] == "E_LIMITS_NOT_OBSERVABLE"
    assert ERROR_STATES["E_LIMITS_NOT_OBSERVABLE"] == ("unknown",)
    value = env["value"]
    assert {row["provider"] for row in value["limits"]} == {"openai", "ollama"}


def test_every_limit_field_is_null_with_a_closed_reason(home: Path) -> None:
    value = _payload(_api(home).limits(read_at=NOW))
    for row in value["limits"]:
        for field_name in LIMIT_FIELDS:
            assert row[field_name] is None, (row["provider"], field_name)
            expected = (
                "NA_PLAN_NOT_PERSISTED"
                if field_name in {"plan_id", "plan_renewal_at"}
                else "NA_LIMITS_NOT_PERSISTED"
            )
            assert row["why"][field_name] == expected


def test_limits_never_invent_a_number(home: Path) -> None:
    value = _payload(_api(home).limits(read_at=NOW))
    for row in value["limits"]:
        for key, item in row.items():
            if key in LIMIT_FIELDS:
                assert item is None
                continue
            assert not isinstance(item, (int, float)) or key == "provider", (key, item)


def test_limits_rows_cover_only_allowlisted_profiles(home: Path) -> None:
    env = _api(home).limits(read_at=NOW)
    assert env["value"]["filters"]["profiles"] == ["alpha"]
    assert {row["profile"] for row in env["value"]["limits"]} == {"alpha"}
    assert "secret-provider" not in json.dumps(env)


def test_limits_with_no_configured_provider_is_still_unknown(tmp_path: Path) -> None:
    root = tmp_path / "hermes"
    _write_config(root / "profiles" / "alpha" / "config.yaml", "sessions:\n  allow_profiles: []\n")
    env = _api(root).limits(read_at=NOW)
    assert env["state"] == "unknown"
    assert env["code"] == "E_LIMITS_NOT_OBSERVABLE"
    assert env["value"]["limits"] == []


def test_limits_default_deny(home: Path) -> None:
    env = fleet_provider_limits(home, cfg=SessionsCfg(allow_profiles=()), read_at=NOW)
    assert env["state"] == "unreachable"
    assert env["code"] == "E_NOT_FOUND"
    assert env["value"] is None


def test_limits_provider_filter_and_pagination(home: Path) -> None:
    value = _payload(_api(home).limits(provider="ollama", read_at=NOW))
    assert [row["provider"] for row in value["limits"]] == ["ollama"]
    page = _payload(_api(home).limits(limit=1, read_at=NOW))
    assert page["pagination"]["limit"] == 1
    assert page["pagination"]["has_more"] is True
    assert page["pagination"]["next_cursor"]
    assert LIMITS_DEFAULT_LIMIT == 200 and LIMITS_MAX_LIMIT == 500


def test_limits_limits_are_clamped(home: Path) -> None:
    value = _payload(_api(home).limits(limit=99_999, read_at=NOW))
    assert value["pagination"]["limit"] == LIMITS_MAX_LIMIT
    assert value["pagination"]["clamped"] is True


def test_limits_cursor_is_invalidated_by_a_config_change(home: Path) -> None:
    # Closure review F1: the limits path must honour the shared revision contract too.
    cursor = _payload(_api(home).limits(limit=1, read_at=NOW))["pagination"]["next_cursor"]
    path = home / "profiles" / "alpha" / "config.yaml"
    os.utime(path, ns=(path.stat().st_atime_ns + 10**9, path.stat().st_mtime_ns + 10**9))
    env = _api(home).limits(limit=1, cursor=cursor, read_at=NOW)
    assert env["code"] == "E_CURSOR_INVALID"


def test_limits_budget_truncation_keeps_both_signals(tmp_path: Path) -> None:
    # Closure review F2: a budget cut on the stub never loses E_LIMITS_NOT_OBSERVABLE,
    # but must still be disclosed via pagination flags and the reason.
    root = tmp_path / "hermes"
    blocks = "\n".join(f"  vendor-{index:03d}:\n    api: openai\n" for index in range(30))
    _write_config(root / "profiles" / "alpha" / "config.yaml", f"providers:\n{blocks}\n")
    env = _api(root, response_budget_bytes=1024).limits(limit=500, read_at=NOW)
    assert env["state"] == "unknown"
    assert env["code"] == "E_LIMITS_NOT_OBSERVABLE"
    value = env["value"]
    assert value["pagination"]["truncated"] is True
    assert value["pagination"]["has_more"] is True
    assert "trimmed" in env["reason"]
    assert 1 <= len(value["limits"]) < 30  # whole rows dropped tail-first, never a partial row
    for row in value["limits"]:
        assert row["provider"]
        assert all(row[field] is None for field in LIMIT_FIELDS)


# --- envelope contract ---------------------------------------------------------------


def test_both_envelopes_satisfy_the_envelope_contract(home: Path) -> None:
    providers_env = _api(home).providers(read_at=NOW)
    limits_env = _api(home).limits(read_at=NOW)
    for env in (providers_env, limits_env):
        assert set(env) >= {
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
        # Re-building through the central builder re-validates state/code legality.
        rebuilt = envelope(
            env["signal"],
            env["value"],
            state=env["state"],
            source=env["source"],
            reason=env["reason"],
            code=env["code"],
            read_at=env["read_at"],
        )
        assert rebuilt["state"] == env["state"]
    assert providers_env["signal"] == "fleet.providers"
    assert limits_env["signal"] == "fleet.provider_limits"


def test_provider_payload_keys_are_the_three_documented_blocks(home: Path) -> None:
    value = _payload(_api(home).providers(read_at=NOW))
    assert set(value) == {"filters", "providers", "pagination"}
    limits_value = _payload(_api(home).limits(read_at=NOW))
    assert set(limits_value) == {"filters", "limits", "pagination"}


def test_redaction_applies_to_provider_names(tmp_path: Path) -> None:
    root = tmp_path / "hermes"
    _write_config(
        root / "profiles" / "alpha" / "config.yaml",
        f"providers:\n  proxy-{SENTINEL}:\n    api: openai\n",
    )
    env = _api(root).providers(read_at=NOW)
    text = json.dumps(env)
    assert SENTINEL not in text
    assert REDACTED in text


def test_extra_redaction_patterns_are_honoured(tmp_path: Path) -> None:
    root = tmp_path / "hermes"
    _write_config(
        root / "profiles" / "alpha" / "config.yaml",
        "providers:\n  internal-host-42:\n    api: openai\n",
    )
    env = fleet_providers(
        root,
        cfg=SessionsCfg(allow_profiles=("alpha",)),
        redaction=RedactionCfg(extra_patterns=("internal-host-\\d+",)),
        read_at=NOW,
    )
    assert "internal-host-42" not in json.dumps(env)
