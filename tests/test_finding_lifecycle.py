"""M3.1c (FM-31c): finding lifecycle status + evidence-derived observation window.

Two layers of coverage:

1. a unit matrix over ``(condition_now, coverage) -> status`` that drives
   :func:`annotate_lifecycle` directly, plus the timestamp probe over every evidence shape
   the rules actually emit;
2. a real-collector pipeline test: synthetic HERMES_HOME -> ``collect_local`` -> rule
   evaluation -> ``fleet_findings`` handler, showing a condition that is observed and then
   cleared reports ``resolved`` with non-null first/last timestamps, and that an unreadable
   section reports ``indeterminate`` rather than ``resolved``.
"""

from __future__ import annotations

import json
import re
import shutil
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from hermes_fleetwatch.core import envelope
from hermes_fleetwatch.core import rules as rules_module
from hermes_fleetwatch.core.config import Config
from hermes_fleetwatch.core.rules import (
    FINDING_SCHEMA_VERSION,
    RULE_COVERAGE,
    Finding,
    annotate_lifecycle,
    observed_window,
)
from hermes_fleetwatch.core.snapshot import NodeSnapshot, collect_local
from hermes_fleetwatch.core.state import collect_cron
from hermes_fleetwatch.mcp_server import tools as tools_module
from hermes_fleetwatch.mcp_server.tools import findings_document
from tests.fixtures import build_hermes_home

NOW = 1_796_578_287


def _env(signal: str, state: str, *, value: Any = None) -> dict[str, Any]:
    code = {
        "unreachable": "E_NOT_FOUND",
        "unknown": "E_PLATFORM_UNSUPPORTED",
        "stale": "E_STALE_BUDGET",
    }.get(state)
    return envelope(
        signal,
        value=[] if value is None and state == "empty" else value,
        state=state,
        reason="" if state in ("ok", "empty") else "synthetic",
        code=code,
    )


def _finding(
    *,
    rule: str = "claim_expired",
    state: str = "firing",
    board: str | None = "main",
    evidence: tuple[dict[str, Any], ...] = (),
) -> Finding:
    return Finding(
        detector="N1",
        rule=rule,
        severity="warning",
        state=state,
        node="node-a",
        board=board,
        profile=None,
        subject="task:abc",
        evidence=evidence,
        first_seen=NOW,
        last_seen=NOW,
        reason="synthetic verdict",
    )


def _boards(tasks_state: str) -> dict[str, dict[str, Any]]:
    return {
        "main": {
            "tasks": _env("kanban.tasks", tasks_state, value=[{"id": "t1"}]),
            "events": _env("kanban.events", "ok", value=[]),
        }
    }


def _sections(
    *,
    boards_state: str = "ok",
    goals_state: str = "ok",
    dispatch_workers_state: str = "ok",
) -> dict[str, Any]:
    return {
        "boards": _boards(boards_state),
        "goals": _env("goals.state", goals_state, value={"rows": []}),
        "loops": _env("loops.state", "ok", value={"rows": []}),
        "cron": _env("cron.state", "ok", value={"cron": []}),
        "worktrees": _env("worktrees.state", "ok", value={"boards": []}),
        "profiles": _env("profiles.status", "ok", value={"profiles": []}),
        "dispatch_guard": {
            "worker_processes": _env("dispatch_guard.worker_processes", dispatch_workers_state),
            "claim_without_assign": _env("dispatch_guard.claim_without_assign", "ok"),
            "auto_decompose": _env("dispatch_guard.auto_decompose", "ok"),
            "config_drift": _env("dispatch_guard.config_drift", "ok"),
        },
    }


# --- (condition_now x coverage) -> status matrix -------------------------------------


@pytest.mark.parametrize("state", ["firing", "ok", "insufficient_evidence"])
@pytest.mark.parametrize("coverage", ["ok", "empty", "unreachable", "unknown", "missing"])
def test_lifecycle_status_matrix(state: str, coverage: str) -> None:
    sections = _sections(boards_state="ok" if coverage == "missing" else coverage)
    if coverage == "missing":
        del sections["boards"]["main"]["tasks"]
    [annotated] = annotate_lifecycle([_finding(state=state)], now=NOW, **sections)

    if state == "firing":
        # The condition evaluates true now: coverage is irrelevant to "ongoing".
        assert annotated.status == "ongoing"
    elif state == "ok":
        expected = "resolved" if coverage in ("ok", "empty") else "indeterminate"
        assert annotated.status == expected
    else:
        # An errored evaluation is never upgraded to resolved, whatever came back.
        assert annotated.status == "indeterminate"


def test_ok_verdict_with_partial_multi_signal_coverage_is_indeterminate() -> None:
    sections = _sections(dispatch_workers_state="unreachable")
    [annotated] = annotate_lifecycle(
        [_finding(rule="worker_stalled", state="ok")], now=NOW, **sections
    )
    assert annotated.status == "indeterminate"


def test_ok_verdict_with_declared_signals_ok_is_resolved() -> None:
    [annotated] = annotate_lifecycle(
        [_finding(rule="worker_stalled", state="ok")], now=NOW, **_sections()
    )
    assert annotated.status == "resolved"


def test_undeclared_rule_never_reports_resolved() -> None:
    [annotated] = annotate_lifecycle([_finding(rule="future_rule", state="ok")], now=NOW)
    assert annotated.status == "indeterminate"


def test_stale_coverage_is_not_trustworthy() -> None:
    sections = _sections(boards_state="stale")
    [annotated] = annotate_lifecycle([_finding(state="ok")], now=NOW, **sections)
    assert annotated.status == "indeterminate"


def test_board_finding_requires_its_own_board_coverage() -> None:
    sections = _sections()
    sections["boards"]["other"] = {"tasks": _env("kanban.tasks", "unreachable")}
    [annotated] = annotate_lifecycle([_finding(state="ok", board="main")], now=NOW, **sections)
    assert annotated.status == "resolved"


def test_missing_board_section_cannot_establish_coverage() -> None:
    [annotated] = annotate_lifecycle([_finding(state="ok")], now=NOW, boards={})
    assert annotated.status == "indeterminate"


def test_every_emitted_rule_declares_a_coverage_contract() -> None:
    source = Path(rules_module.__file__).read_text(encoding="utf-8")
    emitted = set(re.findall(r'rule="([a-z][a-z0-9_]*)"', source))
    assert emitted, "rule literals not found: the regex or the module layout changed"
    assert emitted == set(RULE_COVERAGE)


def test_resolved_rows_are_never_dropped_by_the_annotator() -> None:
    findings = [_finding(state="firing"), _finding(state="ok"), _finding(state="ok")]
    annotated = annotate_lifecycle(findings, now=NOW, **_sections())
    assert len(annotated) == 3
    assert [item.status for item in annotated] == ["ongoing", "resolved", "resolved"]
    # Annotations are the only change: every other field survives verbatim.
    assert annotated[1].to_dict()["evidence"] == []


# --- evidence -> observation window ---------------------------------------------------


def test_absolute_epoch_field_is_used_verbatim() -> None:
    evidence = ({"path": "goals.value.rows[0].last_turn_at", "value": NOW - 500},)
    assert observed_window(evidence, now=NOW) == (NOW - 500, NOW - 500)


def test_precomputed_age_is_converted_against_the_poll_clock() -> None:
    evidence = ({"path": "cron.value.cron[0].ticker_heartbeat.content_age_s", "value": 120},)
    assert observed_window(evidence, now=NOW) == (NOW - 120, NOW - 120)


def test_nested_rows_inside_one_evidence_value_are_scanned() -> None:
    evidence = (
        {
            "path": "boards.main.events.value",
            "value": [{"created_at": NOW - 90}, {"created_at": NOW - 10, "kind": "blocked"}],
        },
    )
    assert observed_window(evidence, now=NOW) == (NOW - 90, NOW - 10)


def test_unsourced_evidence_yields_null_window() -> None:
    evidence = ({"path": "boards.main.tasks.value", "value": 7},)
    assert observed_window(evidence, now=NOW) == (None, None)


def test_future_deadline_is_not_an_observation() -> None:
    evidence = ({"path": "goals.value.rows[0].waiting_until", "value": NOW + 600},)
    assert observed_window(evidence, now=NOW) == (None, None)


def test_sentinel_epoch_is_rejected() -> None:
    evidence = ({"path": "dispatch_guard.value.claims[0].created_at", "value": 5},)
    assert observed_window(evidence, now=NOW) == (None, None)


def test_window_spans_every_sourced_field() -> None:
    evidence = (
        {"path": "goals.value.rows[0].created_at", "value": NOW - 600},
        {"path": "goals.value.rows[0].last_turn_age_s", "value": 300},
        {"path": "goals.value.rows[0].status", "value": "running"},
    )
    assert observed_window(evidence, now=NOW) == (NOW - 600, NOW - 300)


def test_lifecycle_fields_are_additive_in_the_wire_dict() -> None:
    [annotated] = annotate_lifecycle(
        [_finding(evidence=({"path": "goals.value.rows[0].last_turn_at", "value": NOW - 42},))],
        now=NOW,
        **_sections(),
    )
    payload = annotated.to_dict()
    assert payload["status"] == "ongoing"
    assert payload["schema_version"] == FINDING_SCHEMA_VERSION
    assert payload["first_observed_ts"] == NOW - 42
    assert payload["last_observed_ts"] == NOW - 42
    # The M2a fields keep their meaning: the poll clock, not the evidence window.
    assert payload["first_seen"] == NOW
    assert payload["last_seen"] == NOW


def test_finding_records_are_a_v2_contract() -> None:
    """Review F1: the version a consumer reads must predict the shape it gets."""
    assert rules_module.FINDING_SCHEMA_VERSION == 2
    schema_path = Path(rules_module.__file__).parents[1] / "schema" / "core" / "finding.schema.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    assert schema["properties"]["schema_version"]["const"] == rules_module.FINDING_SCHEMA_VERSION
    assert {"status", "first_observed_ts", "last_observed_ts"} <= set(schema["required"])
    [annotated] = annotate_lifecycle([_finding()], now=NOW, **_sections())
    assert annotated.to_dict()["schema_version"] == 2


# --- real collectors -> rules -> handler ----------------------------------------------


def _cfg(home: Path) -> Config:
    return Config.from_mapping(
        {
            "homes": [str(home)],
            "boards": {"include": ["*"]},
            "sessions": {"allow_profiles": ["default", "maint", "chief", "zealot"]},
        }
    )


def _set_goal_last_turn(home: Path, value: int) -> None:
    db = home / "state.db"
    with sqlite3.connect(db) as conn:
        rows = conn.execute(
            "SELECT key, value FROM state_meta WHERE key LIKE 'goal:%' ORDER BY key"
        ).fetchall()
        assert rows, "fixture home has no goal rows"
        key, raw = rows[0]
        payload = json.loads(raw)
        payload["last_turn_at"] = value
        conn.execute("UPDATE state_meta SET value = ? WHERE key = ?", (json.dumps(payload), key))
        conn.commit()


def _single_node(snapshot: Any) -> NodeSnapshot:
    assert isinstance(snapshot, NodeSnapshot), "single-home collection must yield a NodeSnapshot"
    return snapshot


def resolved_rows(payload: dict[str, Any], rule: str) -> list[dict[str, Any]]:
    return [row for row in payload["findings"] if row["rule"] == rule]


def _goal_findings(
    findings: list[dict[str, Any]], state: str | None = None
) -> list[dict[str, Any]]:
    rows = [row for row in findings if row["rule"] == "goal_stalled"]
    if state is not None:
        rows = [row for row in rows if row["state"] == state]
    return rows


def test_pipeline_first_observed_then_cleared_reports_resolved(tmp_path: Path) -> None:
    now = NOW
    home = build_hermes_home(tmp_path, now=now)
    cfg = _cfg(home)
    tmp_root = tmp_path / "tmp"

    # Poll 1: the goal stalled long ago -> ongoing, with the goal's own timestamp cited.
    _set_goal_last_turn(home, now - 5_000)
    snapshot = collect_local(cfg, home=home, now=now, tmp_root=tmp_root)
    [firing] = _goal_findings(_single_node(snapshot).findings, "firing")
    assert firing["status"] == "ongoing"
    assert firing["first_observed_ts"] == now - 5_000
    assert firing["last_observed_ts"] == now - 5_000

    # Poll 2: the goal advanced again -> condition false, coverage ok -> resolved, still listed.
    _set_goal_last_turn(home, now - 10)
    later = now + 60
    snapshot = collect_local(cfg, home=home, now=later, tmp_root=tmp_root)
    [cleared] = _goal_findings(_single_node(snapshot).findings, "ok")
    assert cleared["status"] == "resolved"
    assert cleared["first_observed_ts"] == now - 10
    assert cleared["last_observed_ts"] == now - 10

    # The MCP handler keeps the resolved row in the default view (no silent deletion)...
    document = findings_document(cfg, tmp_root=tmp_root, now=later)
    payload = document["value"]
    resolved = [row for row in payload["findings"] if row["rule"] == "goal_stalled"]
    assert [row["status"] for row in resolved] == ["resolved"]
    assert resolved[0]["first_observed_ts"] == now - 10
    assert payload["counts"]["resolved"] >= 1

    # ...and the wire order keeps live problems ahead of cleared history, so a ``limit``
    # cap truncates resolved rows first.
    rank = {"ongoing": 0, "indeterminate": 1, "resolved": 2}
    ranks = [rank[row["status"]] for row in payload["findings"]]
    assert ranks == sorted(ranks)
    limited = findings_document(cfg, tmp_root=tmp_root, now=later, limit=3)
    kept = limited["value"]["findings"]
    assert [row["status"] for row in kept] == [row["status"] for row in payload["findings"][:3]]
    assert limited["value"]["truncated"] is True
    assert any(row["status"] == "ongoing" for row in kept)

    # Poll 3: the board DB is unreadable. The reclaim window cannot be judged any more, so
    # the verdict drops to insufficient_evidence -- and the lifecycle must not keep saying
    # "resolved" for a condition nobody can evaluate: indeterminate, not resolved.
    board_db = home / "kanban.db"
    board_db.chmod(0o000)
    try:
        blind_at = later + 60
        snapshot = collect_local(cfg, home=home, now=blind_at, tmp_root=tmp_root)
        document = findings_document(cfg, tmp_root=tmp_root, now=blind_at)
    finally:
        board_db.chmod(0o644)
    node = _single_node(snapshot)
    assert node.boards["default"]["tasks"]["state"] == "unreachable"
    [blind] = [
        row for row in node.findings if row["rule"] == "reclaim_storm" and row["board"] == "default"
    ]
    assert blind["state"] == "insufficient_evidence"
    assert blind["status"] == "indeterminate"

    # It was resolved one poll earlier; the same rule is now explicitly *not* resolved.
    assert "resolved" in [row["status"] for row in resolved_rows(payload, "reclaim_storm")]
    rows = [
        row
        for row in document["value"]["findings"]
        if row["rule"] == "reclaim_storm" and row["board"] == "default"
    ]
    assert rows and all(row["status"] != "resolved" for row in rows)
    assert all(row["state"] != "ok" for row in rows)


# --- default view + response budget (review F3) ----------------------------------------


def _stub_board() -> dict[str, dict[str, Any]]:
    return {
        "default": {
            signal: _env(f"kanban.{signal}", "ok", value=[])
            for signal in ("tasks", "runs", "events", "comments", "freshness")
        }
    }


def _lifecycle_rows() -> list[dict[str, Any]]:
    """Real annotator rows: ``ok`` verdicts with and without feeding coverage."""
    blind = [
        # ok verdicts computed over an unreadable board: blind spots, not clearance.
        _finding(rule="worker_stalled", state="ok"),
        _finding(rule="claim_expired", state="ok"),
        _finding(rule="reclaim_storm", state="firing"),
        _finding(rule="unreachable_board", state="insufficient_evidence"),
    ]
    rows = [
        finding.to_dict()
        for finding in annotate_lifecycle(blind, now=NOW, **_sections(boards_state="unreachable"))
    ]
    cleared = [_finding(rule="goal_stalled", state="ok")]
    rows += [finding.to_dict() for finding in annotate_lifecycle(cleared, now=NOW, **_sections())]
    return rows


def _stub_snapshot(home: Path, rows: list[dict[str, Any]]) -> NodeSnapshot:
    return NodeSnapshot(
        node=_env("node.status", "ok"),
        boards=_stub_board(),
        gateway=_env("gateway.status", "ok"),
        profiles=_env("profiles.status", "ok"),
        config_echo={},
        home=str(home),
        read_at=NOW,
        findings=rows,
    )


@pytest.fixture()
def lifecycle_doc(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Config:
    home = build_hermes_home(tmp_path, now=NOW)
    snapshot = _stub_snapshot(home, _lifecycle_rows())
    monkeypatch.setattr(tools_module, "_collect", lambda *args, **kwargs: snapshot)
    return _cfg(home)


def test_default_view_keeps_ok_indeterminate_blind_spots(lifecycle_doc: Config) -> None:
    payload = findings_document(lifecycle_doc, now=NOW)["value"]
    blind = [
        row
        for row in payload["findings"]
        if row["state"] == "ok" and row["status"] == "indeterminate"
    ]
    assert {row["rule"] for row in blind} == {"worker_stalled", "claim_expired"}
    assert [row["status"] for row in payload["findings"]] == [
        "ongoing",
        "indeterminate",
        "indeterminate",
        "indeterminate",
        "resolved",
    ]
    assert payload["counts"]["indeterminate"] == 3
    assert payload["counts"]["ok"] == 3
    # The audit flag is a compatibility echo: every row is already in the default view.
    audit = findings_document(lifecycle_doc, now=NOW, all_findings=True)["value"]
    assert audit["findings"] == payload["findings"]


def test_counts_stay_exact_when_limit_truncates(lifecycle_doc: Config) -> None:
    full = findings_document(lifecycle_doc, now=NOW)["value"]
    capped = findings_document(lifecycle_doc, now=NOW, limit=2)["value"]
    assert len(capped["findings"]) == capped["total"] == 2
    assert capped["truncated"] is True
    assert [row["status"] for row in capped["findings"]] == ["ongoing", "indeterminate"]
    # Counts are tallied before the cap, so truncation never under-reports.
    assert capped["counts"] == full["counts"]
    assert capped["counts"]["ongoing"] + capped["counts"]["indeterminate"] > capped["total"]


def test_truncated_flag_only_when_the_cap_cuts(lifecycle_doc: Config) -> None:
    full = findings_document(lifecycle_doc, now=NOW)["value"]
    assert full["truncated"] is False
    assert findings_document(lifecycle_doc, now=NOW, limit=1)["value"]["truncated"] is True
    exact = findings_document(lifecycle_doc, now=NOW, limit=len(full["findings"]))["value"]
    assert exact["truncated"] is False
    assert exact["findings"] == full["findings"]


def test_limit_cap_bounds_the_response_payload(lifecycle_doc: Config) -> None:
    full = findings_document(lifecycle_doc, now=NOW)
    capped = findings_document(lifecycle_doc, now=NOW, limit=2)
    assert len(capped["value"]["findings"]) == 2
    # The budget knob trims the payload without inventing or reordering rows.
    assert capped["value"]["findings"] == full["value"]["findings"][:2]
    assert len(json.dumps(capped)) < len(json.dumps(full))


# --- partial coverage must not report resolved (F4, issue #11) --------------------------


def test_unreadable_state_db_turns_resolved_into_indeterminate(tmp_path: Path) -> None:
    """A goal that cleared is *not* resolved while a state.db went unread.

    The goals envelope stays ``ok`` — root and ``maint`` were read fine — but it carries
    ``excluded_sources``, so the absence of the stalled goal is unproven for the excluded
    profile. Reporting ``resolved`` there is the false-resolved leak from issue #11.
    """
    now = NOW
    home = build_hermes_home(tmp_path, now=now)
    cfg = _cfg(home)
    tmp_root = tmp_path / "tmp"

    # Full coverage: the goal advanced, so the stalled-condition finding resolves.
    _set_goal_last_turn(home, now - 10)
    node = _single_node(collect_local(cfg, home=home, now=now, tmp_root=tmp_root))
    assert node.goals["state"] == "ok"
    assert "excluded_sources" not in node.goals
    [cleared] = _goal_findings(node.findings, "ok")
    assert cleared["status"] == "resolved"

    # One more profile state.db appears and cannot be read: still ``ok``, but partial.
    hidden = home / "profiles" / "zealot"
    hidden.mkdir(parents=True, exist_ok=True)
    shutil.copy(home / "state.db", hidden / "state.db")
    (hidden / "state.db").chmod(0o000)
    try:
        later = now + 60
        node = _single_node(collect_local(cfg, home=home, now=later, tmp_root=tmp_root))
        document = findings_document(cfg, tmp_root=tmp_root, now=later)
    finally:
        (hidden / "state.db").chmod(0o644)

    assert node.goals["state"] == "ok", "the vocabulary must not change: rows were still read"
    assert node.goals["excluded_sources"] == 1
    assert "unreachable and excluded" in node.goals["reason"]
    rows = _goal_findings(document["value"]["findings"], "ok")
    assert rows, "the cleared goal is still reported, just not as resolved"
    assert all(row["status"] == "indeterminate" for row in rows)
    assert all(row["first_observed_ts"] is not None for row in rows)


def test_full_coverage_still_resolves(tmp_path: Path) -> None:
    """The guard must not weaken the normal case: a complete read still clears."""
    home = build_hermes_home(tmp_path, now=NOW)
    cfg = _cfg(home)

    _set_goal_last_turn(home, NOW - 10)
    node = _single_node(collect_local(cfg, home=home, now=NOW, tmp_root=tmp_path / "tmp"))
    goals = node.goals
    assert goals["state"] == "ok"
    assert goals.get("excluded_sources", 0) == 0
    [cleared] = _goal_findings(node.findings, "ok")
    assert cleared["status"] == "resolved"


def test_unreadable_cron_dir_is_an_excluded_source(tmp_path: Path) -> None:
    """``Path.is_dir`` cannot tell "not installed" from "permission denied" — we can."""
    home = build_hermes_home(tmp_path, now=NOW)
    cron_dir = home / "profiles" / "maint" / "cron"
    assert cron_dir.is_dir()
    cron_dir.chmod(0o000)
    try:
        cron = collect_cron(
            home,
            _cfg(home),
            now=NOW,
            tmp_root=tmp_path / "tmp",
            copy_small_max_bytes=1 << 20,
            pid_alive=lambda _pid: False,
        )
    finally:
        cron_dir.chmod(0o755)
    row = next(item for item in cron["value"]["cron"] if item["profile"] == "maint")
    assert row["unreadable"] is True
    # No member read was even attempted: on Python 3.11/3.12 ``Path.is_file`` re-raises
    # EACCES, so touching jobs.json/locks here would crash the collector instead of
    # degrading it (that is how this test failed on CI before the guard).
    assert row["jobs"] is None
    assert row["locks"] == {}
    # Unreadable is not absent: "no cron jobs" would be a claim we cannot make.
    assert "maint" not in cron["value"]["absent"]
    assert cron["value"]["excluded"] == ["maint"]
    assert cron["excluded_sources"] == 1
