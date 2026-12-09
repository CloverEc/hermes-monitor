"""Config validation tests (DESIGN §6.4)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from hermes_fleetwatch.core.config import (
    Config,
    ConfigError,
    HttpCfg,
    JournalCfg,
    NodeConfig,
    PollCfg,
    RedactionCfg,
    SessionsCfg,
    ThresholdsCfg,
    load_json_file,
)


def minimal(**extra: object) -> dict[str, object]:
    data: dict[str, object] = {"homes": ["/srv/hermes-a"]}
    data.update(extra)
    return data


def test_homes_required() -> None:
    with pytest.raises(ConfigError, match=r"\$\.homes is required"):
        Config.from_mapping({})


def test_homes_must_be_non_empty() -> None:
    with pytest.raises(ConfigError, match="at least one"):
        Config.from_mapping({"homes": []})


def test_homes_must_be_a_list() -> None:
    with pytest.raises(ConfigError, match=r"\$\.homes must be a list of paths"):
        Config.from_mapping({"homes": "/srv/hermes"})


def test_home_entry_must_be_non_empty_string() -> None:
    with pytest.raises(ConfigError, match=r"\$\.homes\[1\]"):
        Config.from_mapping({"homes": ["/srv/a", ""]})
    with pytest.raises(ConfigError, match=r"\$\.homes\[0\]"):
        Config.from_mapping({"homes": [42]})


def test_defaults_match_design() -> None:
    cfg = Config.from_mapping(minimal())
    assert cfg.homes == (Path("/srv/hermes-a"),)
    assert cfg.poll == PollCfg()
    assert cfg.thresholds == ThresholdsCfg()
    assert cfg.journal == JournalCfg()
    assert cfg.http == HttpCfg()
    assert cfg.redaction == RedactionCfg()
    assert cfg.sessions == SessionsCfg()
    assert cfg.thresholds.resume_grace_polls == 2
    assert cfg.thresholds.orphan_retention_override_days is None
    assert cfg.thresholds.reclaim_storm_per_10min == 5
    assert cfg.poll.copy_small_max_bytes == 33_554_432


def test_rule_thresholds_match_design_section_6_4() -> None:
    cfg = Config.from_mapping(minimal())
    assert cfg.thresholds.heartbeat_stale_s == 3600
    assert cfg.thresholds.claim_stale_s == 14_400
    assert cfg.thresholds.goal_stall_s == 900
    assert cfg.thresholds.loop_ticker_s == 200
    assert cfg.thresholds.cron_heartbeat_s == 200
    assert cfg.thresholds.barrier_wait_s == 1800
    assert cfg.thresholds.barrier_grace_s == 120
    assert cfg.thresholds.blocked_stale_s == 86_400
    assert cfg.thresholds.failure_limit == 2
    assert cfg.thresholds.aggressive is False


def test_rule_thresholds_are_overridable() -> None:
    cfg = Config.from_mapping(
        minimal(
            thresholds={
                "heartbeat_stale_s": 120,
                "goal_stall_s": 60,
                "loop_ticker_s": 30,
                "barrier_wait_s": 90,
                "aggressive": True,
            }
        )
    )
    assert cfg.thresholds.heartbeat_stale_s == 120
    assert cfg.thresholds.goal_stall_s == 60
    assert cfg.thresholds.loop_ticker_s == 30
    assert cfg.thresholds.barrier_wait_s == 90
    assert cfg.thresholds.aggressive is True


def test_unknown_rule_threshold_is_rejected() -> None:
    with pytest.raises(ConfigError, match="unknown key"):
        Config.from_mapping(minimal(thresholds={"heartbeat_stale_seconds": 3600}))


def test_full_mapping_roundtrip_is_json_serialisable() -> None:
    data = {
        "homes": ["/srv/a", "~/hermes-b"],
        "nodes": [
            {"name": "thinkpad", "ssh_user": "ops", "ssh_key": "~/.ssh/id_ro", "enabled": True},
            {"name": "mini"},
        ],
        "poll": {
            "interval_s": 15,
            "stale_factor": 3,
            "ssh_timeout_s": 4,
            "copy_small_max_bytes": 1024,
        },
        "thresholds": {
            "heartbeat_stall_s": 120,
            "resume_grace_polls": 4,
            "goal_stall_s": 600,
            "loop_ticker_s": 120,
            "orphan_retention_override_days": 3,
            "reclaim_storm_per_10min": 9,
            "worker_pid_trust": False,
        },
        "journal": {"path": "/tmp/journal", "daily_retention_days": 7, "node_timeout_s": 3},
        "http": {"host": "127.0.0.1", "port": 8765},
        "redaction": {"extra_patterns": ["X-[0-9]+"], "extra_patterns_file": "/etc/extra"},
    }
    cfg = Config.from_mapping(data)
    assert cfg.nodes[0] == NodeConfig("thinkpad", "ops", "~/.ssh/id_ro", True)
    assert cfg.nodes[1] == NodeConfig("mini")
    assert cfg.poll.interval_s == 15
    assert cfg.poll.stale_factor == 3.0
    assert cfg.thresholds.worker_pid_trust is False
    assert cfg.http.port == 8765
    assert cfg.redaction.extra_patterns == ("X-[0-9]+",)

    encoded = cfg.to_dict()
    assert encoded["homes"][1] == str(Path("~/hermes-b").expanduser())
    assert encoded["poll"]["ssh_timeout_s"] == 4.0
    json.dumps(encoded)  # must not raise


def test_unknown_top_level_key_rejected() -> None:
    with pytest.raises(ConfigError, match=r"\$ has unknown key"):
        Config.from_mapping(minimal(bogus=1))


def test_unknown_nested_key_rejected() -> None:
    with pytest.raises(ConfigError, match=r"\$\.poll has unknown key"):
        Config.from_mapping(minimal(poll={"interval": 5}))


def test_interval_type_error_names_field_path() -> None:
    with pytest.raises(ConfigError, match=r"\$\.poll\.interval_s must be an integer"):
        Config.from_mapping(minimal(poll={"interval_s": "60"}))


def test_bool_is_not_an_integer() -> None:
    with pytest.raises(ConfigError, match=r"\$\.poll\.interval_s must be an integer"):
        Config.from_mapping(minimal(poll={"interval_s": True}))


def test_float_fields_accept_ints() -> None:
    cfg = Config.from_mapping(minimal(poll={"stale_factor": 3}))
    assert cfg.poll.stale_factor == 3.0


def test_float_rejects_string() -> None:
    with pytest.raises(ConfigError, match=r"\$\.poll\.stale_factor must be a number"):
        Config.from_mapping(minimal(poll={"stale_factor": "2x"}))


def test_orphan_override_accepts_none_and_int() -> None:
    assert (
        Config.from_mapping(
            minimal(thresholds={"orphan_retention_override_days": None})
        ).thresholds.orphan_retention_override_days
        is None
    )
    cfg = Config.from_mapping(minimal(thresholds={"orphan_retention_override_days": 7}))
    assert cfg.thresholds.orphan_retention_override_days == 7


def test_bool_field_type_error() -> None:
    with pytest.raises(ConfigError, match=r"worker_pid_trust must be a boolean"):
        Config.from_mapping(minimal(thresholds={"worker_pid_trust": "yes"}))


def test_nodes_defaults_and_nullable_ssh() -> None:
    cfg = Config.from_mapping(minimal(nodes=[{"name": "n1", "ssh_user": None}]))
    assert cfg.nodes == (NodeConfig("n1", None, None, True),)


def test_nodes_must_be_a_list() -> None:
    with pytest.raises(ConfigError, match=r"\$\.nodes must be a list"):
        Config.from_mapping(minimal(nodes="thinkpad"))


def test_node_requires_name() -> None:
    with pytest.raises(ConfigError, match=r"\$\.nodes\[0\]\.name is required"):
        Config.from_mapping(minimal(nodes=[{"ssh_user": "ops"}]))


def test_node_unknown_key_rejected() -> None:
    with pytest.raises(ConfigError, match=r"\$\.nodes\[0\] has unknown key"):
        Config.from_mapping(minimal(nodes=[{"name": "n1", "password": "x"}]))


def test_node_enabled_type() -> None:
    with pytest.raises(ConfigError, match=r"enabled must be a boolean"):
        Config.from_mapping(minimal(nodes=[{"name": "n1", "enabled": "yes"}]))


def test_http_port_type() -> None:
    with pytest.raises(ConfigError, match=r"\$\.http\.port must be an integer"):
        Config.from_mapping(minimal(http={"port": "80"}))


def test_redaction_patterns_must_be_strings() -> None:
    with pytest.raises(ConfigError, match=r"\$\.redaction\.extra_patterns\[0\]"):
        Config.from_mapping(minimal(redaction={"extra_patterns": [1]}))


def test_redaction_patterns_must_be_list() -> None:
    with pytest.raises(ConfigError, match="must be a list of strings"):
        Config.from_mapping(minimal(redaction={"extra_patterns": "abc"}))


def test_section_must_be_object() -> None:
    with pytest.raises(ConfigError, match=r"\$\.journal must be an object"):
        Config.from_mapping(minimal(journal=["x"]))


def test_load_json_file(tmp_path: Path) -> None:
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"homes": ["/srv/a"], "poll": {"interval_s": 30}}), encoding="utf-8")
    cfg = load_json_file(path)
    assert cfg.poll.interval_s == 30


def test_load_json_file_bad_json(tmp_path: Path) -> None:
    path = tmp_path / "config.json"
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(ConfigError, match="invalid JSON"):
        load_json_file(path)


def test_load_json_file_must_be_object(tmp_path: Path) -> None:
    path = tmp_path / "config.json"
    path.write_text("[]", encoding="utf-8")
    with pytest.raises(ConfigError, match="must be a JSON object"):
        load_json_file(path)


def test_load_json_file_missing(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="cannot read config"):
        load_json_file(tmp_path / "absent.json")


def test_boards_scope_defaults_to_include_nothing() -> None:
    """RV-M1 R-B4-1: include-only, and empty means no board is surfaced."""
    cfg = Config.from_mapping({"homes": ["/srv/a"]})
    assert cfg.boards.include == ()
    assert cfg.boards.exclude == ()
    assert cfg.boards.matches("default") is False


def test_boards_scope_patterns_and_exclude() -> None:
    cfg = Config.from_mapping(
        minimal(boards={"include": ["hermes-*", "default"], "exclude": ["hermes-scratch"]})
    )
    assert cfg.boards.matches("hermes-maint") is True
    assert cfg.boards.matches("default") is True
    assert cfg.boards.matches("hermes-scratch") is False
    assert cfg.boards.matches("other-team") is False
    assert cfg.to_dict()["boards"] == {
        "include": ["hermes-*", "default"],
        "exclude": ["hermes-scratch"],
    }


def test_boards_scope_rejects_bad_types() -> None:
    with pytest.raises(ConfigError):
        Config.from_mapping(minimal(boards={"include": "hermes-maint"}))
    with pytest.raises(ConfigError):
        Config.from_mapping(minimal(boards={"include": [1]}))
    with pytest.raises(ConfigError):
        Config.from_mapping(minimal(boards={"surfaced": ["*"]}))


# --- sessions (DESIGN §5.9, §6.4, M3a) ----------------------------------------------


def test_sessions_defaults_match_design() -> None:
    cfg = Config.from_mapping(minimal())
    assert cfg.sessions.allow_profiles == ()
    assert cfg.sessions.default_limit == 30
    assert cfg.sessions.max_limit == 100
    assert cfg.sessions.max_message_chars == 4000
    assert cfg.sessions.response_budget_bytes == 65_536


def test_sessions_allowlist_is_empty_by_default_so_nothing_is_readable() -> None:
    # An empty allowlist must be a hard deny, never "all profiles".
    cfg = Config.from_mapping(minimal())
    assert "maint-lead" not in cfg.sessions.allow_profiles


def test_sessions_section_parses_and_roundtrips() -> None:
    cfg = Config.from_mapping(
        minimal(
            sessions={
                "allow_profiles": ["maint-lead", "ops.2"],
                "default_limit": 10,
                "max_limit": 50,
                "max_message_chars": 1000,
                "response_budget_bytes": 8192,
            }
        )
    )
    assert cfg.sessions.allow_profiles == ("maint-lead", "ops.2")
    assert cfg.sessions.default_limit == 10
    assert cfg.sessions.to_dict() == {
        "allow_profiles": ["maint-lead", "ops.2"],
        "default_limit": 10,
        "max_limit": 50,
        "max_message_chars": 1000,
        "response_budget_bytes": 8192,
    }
    json.dumps(cfg.to_dict())


def test_sessions_max_limit_cannot_exceed_the_design_ceiling() -> None:
    with pytest.raises(ConfigError, match=r"\$\.sessions\.max_limit"):
        Config.from_mapping(minimal(sessions={"max_limit": 101}))


def test_sessions_default_limit_must_not_exceed_max_limit() -> None:
    with pytest.raises(ConfigError, match=r"default_limit"):
        Config.from_mapping(minimal(sessions={"default_limit": 60, "max_limit": 50}))


@pytest.mark.parametrize("bad", ["", "..", "../etc", "a/b", ".dot", "x" * 65, "sp ace"])
def test_sessions_allow_profiles_rejects_unusable_names(bad: str) -> None:
    with pytest.raises(ConfigError, match=r"allow_profiles"):
        Config.from_mapping(minimal(sessions={"allow_profiles": [bad]}))


def test_sessions_allow_profiles_must_be_a_list_of_strings() -> None:
    with pytest.raises(ConfigError, match=r"allow_profiles"):
        Config.from_mapping(minimal(sessions={"allow_profiles": "maint-lead"}))


def test_sessions_rejects_unknown_keys() -> None:
    with pytest.raises(ConfigError, match=r"unknown key"):
        Config.from_mapping(minimal(sessions={"allow_profile": ["x"]}))
