"""M3a session-history surface (DESIGN §5.9).

The fixtures build a synthetic ``state.db`` from the *verified* storage schema — the
``sessions``/``messages`` DDL is copied verbatim from a live profile database, so a
column rename in Hermes shows up here as a schema-drift failure rather than a silent
wrong answer.
"""

from __future__ import annotations

import ast
import dataclasses
import json
import re
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from hermes_fleetwatch.__main__ import EXIT_OK, EXIT_PARTIAL, main
from hermes_fleetwatch.core import sessions
from hermes_fleetwatch.core.config import SessionsCfg
from hermes_fleetwatch.core.sessions import (
    MESSAGE_COLUMNS,
    SESSION_COLUMNS,
    SessionsApi,
    session_messages,
    session_relations,
    session_search,
    sessions_list,
)

BASE = 1_767_000_000.0

SESSIONS_DDL = """
CREATE TABLE sessions (
    id TEXT PRIMARY KEY,
    runtime_revision INTEGER NOT NULL DEFAULT 0,
    runtime_generation INTEGER NOT NULL DEFAULT 0,
    source TEXT NOT NULL,
    created_source TEXT,
    user_id TEXT,
    session_key TEXT,
    chat_id TEXT,
    chat_type TEXT,
    thread_id TEXT,
    display_name TEXT,
    origin_json TEXT,
    expiry_finalized INTEGER DEFAULT 0,
    model TEXT,
    model_config TEXT,
    system_prompt TEXT,
    system_prompt_hash TEXT,
    parent_session_id TEXT,
    started_at REAL NOT NULL,
    ended_at REAL,
    end_reason TEXT,
    message_count INTEGER DEFAULT 0,
    tool_call_count INTEGER DEFAULT 0,
    input_tokens INTEGER DEFAULT 0,
    output_tokens INTEGER DEFAULT 0,
    cache_read_tokens INTEGER DEFAULT 0,
    cache_write_tokens INTEGER DEFAULT 0,
    reasoning_tokens INTEGER DEFAULT 0,
    cwd TEXT,
    git_branch TEXT,
    git_repo_root TEXT,
    git_metadata_generation INTEGER NOT NULL DEFAULT 0,
    billing_provider TEXT,
    billing_base_url TEXT,
    billing_mode TEXT,
    estimated_cost_usd REAL,
    actual_cost_usd REAL,
    cost_status TEXT,
    cost_source TEXT,
    pricing_version TEXT,
    title TEXT,
    title_source TEXT,
    last_activity_at REAL,
    last_activity_description TEXT,
    last_activity_provenance TEXT,
    api_call_count INTEGER DEFAULT 0,
    handoff_state TEXT,
    handoff_platform TEXT,
    handoff_error TEXT,
    compression_failure_cooldown_until REAL,
    compression_failure_error TEXT,
    compression_fallback_streak INTEGER NOT NULL DEFAULT 0,
    compression_ineffective_count INTEGER NOT NULL DEFAULT 0,
    compression_recovery_deadline REAL,
    compression_overload_streak INTEGER NOT NULL DEFAULT 0,
    profile_name TEXT,
    transport_profile TEXT,
    rewind_count INTEGER NOT NULL DEFAULT 0,
    archived INTEGER NOT NULL DEFAULT 0,
    auto_archived INTEGER NOT NULL DEFAULT 0,
    pinned INTEGER NOT NULL DEFAULT 0,
    hidden INTEGER NOT NULL DEFAULT 0,
    last_read_at REAL,
    tool_names TEXT,
    transcript_revision INTEGER NOT NULL DEFAULT 0,
    prompt_cache_clock TEXT,
    FOREIGN KEY (parent_session_id) REFERENCES sessions(id),
    FOREIGN KEY (system_prompt_hash) REFERENCES system_prompts(hash)
)
"""

MESSAGES_DDL = """
CREATE TABLE messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES sessions(id),
    role TEXT NOT NULL,
    content TEXT,
    tool_call_id TEXT,
    tool_calls TEXT,
    tool_name TEXT,
    effect_disposition TEXT,
    timestamp REAL NOT NULL,
    token_count INTEGER,
    finish_reason TEXT,
    reasoning TEXT,
    reasoning_content TEXT,
    reasoning_details TEXT,
    codex_reasoning_items TEXT,
    codex_message_items TEXT,
    platform_message_id TEXT,
    observed INTEGER DEFAULT 0,
    _compressed_summary INTEGER NOT NULL DEFAULT 0,
    active INTEGER NOT NULL DEFAULT 1,
    compacted INTEGER NOT NULL DEFAULT 0,
    api_content TEXT,
    display_kind TEXT,
    display_metadata TEXT,
    display_identity BLOB,
    display_order INTEGER,
    message_uid TEXT,
    absorbed_message_uids TEXT,
    tool_call_uids TEXT,
    tool_call_uid TEXT
)
"""

MINIMAL_MESSAGES_DDL = """
CREATE TABLE messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    role TEXT NOT NULL,
    content TEXT,
    timestamp REAL NOT NULL
)
"""

SUPPORT_DDL = """
CREATE TABLE state_meta (key TEXT PRIMARY KEY, value TEXT);

CREATE TABLE async_delegations (
    delegation_id TEXT PRIMARY KEY,
    origin_session TEXT NOT NULL,
    origin_ui_session_id TEXT NOT NULL DEFAULT '',
    parent_session_id TEXT,
    state TEXT NOT NULL,
    dispatched_at REAL NOT NULL,
    completed_at REAL,
    updated_at REAL NOT NULL,
    event_json TEXT,
    result_json TEXT,
    delivery_state TEXT NOT NULL DEFAULT 'pending',
    delivery_attempts INTEGER NOT NULL DEFAULT 0,
    delivered_at REAL,
    owner_pid INTEGER,
    owner_started_at INTEGER,
    task_json TEXT,
    owner_execution_id TEXT,
    delivery_claim TEXT,
    delivery_claimed_at REAL,
    origin_session_id TEXT NOT NULL DEFAULT ''
);

CREATE TABLE resumable_subagents (
    subagent_id TEXT PRIMARY KEY,
    state TEXT NOT NULL,
    pinned INTEGER NOT NULL DEFAULT 0,
    stop_cause TEXT,
    owner_pid INTEGER,
    owner_started_at INTEGER,
    record_json TEXT NOT NULL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    expires_at REAL
);

CREATE TABLE worker_executions (
    execution_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    owner_epoch INTEGER NOT NULL,
    generation INTEGER NOT NULL,
    status TEXT NOT NULL,
    adoption_digest TEXT NOT NULL,
    last_sequence INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX idx_messages_session ON messages(session_id, timestamp);
CREATE INDEX idx_sessions_effective_activity
    ON sessions(COALESCE(last_activity_at, started_at) DESC, started_at DESC);
"""


class Home:
    """A throw-away HERMES_HOME holding one profile database."""

    def __init__(self, root: Path, profile: str = "alpha") -> None:
        self.root = root
        self.profile = profile
        self.path = root / "profiles" / profile / "state.db"

    def build(
        self,
        *,
        fts: bool = True,
        minimal_messages: bool = False,
        revision: str | None = "42",
        other_profiles: tuple[str, ...] = (),
    ) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        for extra in other_profiles:
            (self.root / "profiles" / extra).mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(self.path)
        con.executescript(SESSIONS_DDL)
        con.executescript(MINIMAL_MESSAGES_DDL if minimal_messages else MESSAGES_DDL)
        con.executescript(SUPPORT_DDL)
        if fts:
            # Contentless FTS5, as on the live host: rows are keyed by ``rowid`` which
            # is the messages id, so the join is identical to the external-content case.
            con.execute(
                "CREATE VIRTUAL TABLE messages_fts USING fts5("
                "content, tool_name, tool_calls, content='')"
            )
        if revision is not None:
            con.execute(
                "INSERT INTO state_meta (key, value) VALUES (?, ?)",
                ("sessions_list_revision", revision),
            )
        con.commit()
        self.con = con
        return con

    # --- row helpers ---------------------------------------------------------------

    def add_session(
        self,
        con: sqlite3.Connection,
        session_id: str,
        *,
        profile: str | None = None,
        started: float = BASE,
        last: float | None = None,
        title: str = "session",
        parent: str | None = None,
        archived: int = 0,
        hidden: int = 0,
        pinned: int = 0,
        source: str = "cli",
        model: str = "test-model",
        message_count: int = 0,
        tool_call_count: int = 0,
    ) -> str:
        con.execute(
            "INSERT INTO sessions (id, source, started_at, last_activity_at, profile_name,"
            " title, parent_session_id, archived, hidden, pinned, message_count,"
            " tool_call_count, model, origin_json, system_prompt, model_config, cwd,"
            " git_branch) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                session_id,
                source,
                started,
                last,
                profile or self.profile,
                title,
                parent,
                archived,
                hidden,
                pinned,
                message_count,
                tool_call_count,
                model,
                '{"channel": "telegram"}',
                "SYSTEM PROMPT DO NOT LEAK",
                '{"temperature": 0.7}',
                "/Users/secret/project",
                "main",
            ),
        )
        con.commit()
        return session_id

    def add_message(
        self,
        con: sqlite3.Connection,
        session_id: str,
        role: str,
        content: str | None,
        *,
        ts: float = BASE,
        active: int = 1,
        compacted: int = 0,
        compressed: int = 0,
        tool_name: str | None = None,
        tool_calls: str | None = None,
        tool_call_id: str | None = None,
        uid: str | None = None,
        absorbed: str | None = None,
        display_order: int | None = None,
        fts: bool = True,
    ) -> int:
        cur = con.execute(
            "INSERT INTO messages (session_id, role, content, timestamp, active, compacted,"
            " _compressed_summary, tool_name, tool_calls, tool_call_id, message_uid,"
            " absorbed_message_uids, display_order)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                session_id,
                role,
                content,
                ts,
                active,
                compacted,
                compressed,
                tool_name,
                tool_calls,
                tool_call_id,
                uid,
                absorbed,
                display_order,
            ),
        )
        message_id = int(cur.lastrowid or 0)
        if fts:
            con.execute(
                "INSERT INTO messages_fts (rowid, content, tool_name, tool_calls) VALUES (?,?,?,?)",
                (message_id, content or "", tool_name or "", ""),
            )
        con.commit()
        return message_id


@pytest.fixture()
def home(tmp_path: Path) -> Home:
    holder = Home(tmp_path / "home")
    holder.build()
    return holder


@pytest.fixture()
def cfg() -> SessionsCfg:
    return SessionsCfg(allow_profiles=("alpha",))


def _kw(tmp_path: Path, cfg: SessionsCfg, **extra: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "cfg": cfg,
        "tmp_root": str(tmp_path / "tmp"),
        "read_at": 1_767_000_500,
    }
    base.update(extra)
    return base


def _ids(env: dict[str, Any]) -> list[int]:
    return [row["id"] for row in env["value"]["messages"]]


def _drain(fn: Any, **kwargs: Any) -> list[int]:
    seen: list[int] = []
    cursor = None
    for _ in range(50):
        env = fn(cursor=cursor, **kwargs)
        assert env["state"] == "ok", env
        seen.extend(_ids(env))
        if not env["value"]["has_more"]:
            return seen
        cursor = env["value"]["next_cursor"]
        assert cursor
    raise AssertionError("pagination did not terminate")


# --- envelope shape -----------------------------------------------------------------


def test_envelope_matches_published_schema(tmp_path: Path, home: Home, cfg: SessionsCfg) -> None:
    schema = json.loads(
        (
            Path(sessions.__file__).resolve().parents[1]
            / "schema"
            / "core"
            / "envelope.schema.json"
        ).read_text(encoding="utf-8")
    )
    home.add_session(home.con, "s1")
    env = sessions_list(home.root, "alpha", **_kw(tmp_path, cfg))
    assert set(schema["required"]) <= set(env)
    assert env["state"] in schema["properties"]["state"]["enum"]
    assert env["signal"] == "sessions.list"


# --- allowlist and availability -----------------------------------------------------


def test_allowlist_denies_unknown_and_disallowed_identically(tmp_path: Path, home: Home) -> None:
    home.add_session(home.con, "s1")
    cfg = SessionsCfg(allow_profiles=("other",))
    denied_known = sessions_list(home.root, "alpha", **_kw(tmp_path, cfg))
    denied_unknown = sessions_list(home.root, "ghost", **_kw(tmp_path, cfg))
    # Neither profile is allow-listed here, so the two responses must be identical:
    # a caller cannot infer whether a profile directory exists.
    assert denied_known == denied_unknown
    assert denied_known["state"] == "unreachable"
    # QA-001: the unified deny code. A denial and a target that is not there are the
    # same answer, so the code cannot be used as an existence oracle.
    assert denied_known["code"] == "E_NOT_FOUND"
    assert denied_known["source"] == ""
    assert denied_known["value"] is None


def test_traversal_and_empty_profile_names_are_forbidden(tmp_path: Path, home: Home) -> None:
    cfg = SessionsCfg(allow_profiles=("alpha",))
    for name in ("", "../alpha", "alpha/../beta", ".hidden", "a" * 65):
        env = sessions_list(home.root, name, **_kw(tmp_path, cfg))
        assert env["code"] == "E_NOT_FOUND", name


def test_missing_database_is_unreachable_not_empty(tmp_path: Path, home: Home) -> None:
    cfg = SessionsCfg(allow_profiles=("alpha", "beta"))
    env = sessions_list(home.root, "beta", **_kw(tmp_path, cfg))
    assert env["state"] == "unreachable"
    assert env["code"] == "E_NOT_FOUND"
    assert env["source"].endswith("profiles/beta/state.db")


def test_permitted_but_empty_profile_is_ok_with_empty_items(tmp_path: Path) -> None:
    holder = Home(tmp_path / "empty")
    holder.build()
    cfg = SessionsCfg(allow_profiles=("alpha",))
    env = sessions_list(holder.root, "alpha", **_kw(tmp_path, cfg))
    assert env["state"] == "ok"
    assert env["value"]["sessions"] == []
    assert env["value"]["count"] == 0
    assert env["value"]["has_more"] is False
    assert env["value"]["next_cursor"] is None
    assert env["value"]["revision"] == 42


def test_revision_falls_back_to_max_rowid(tmp_path: Path) -> None:
    holder = Home(tmp_path / "norev")
    holder.build(revision=None)
    holder.add_session(holder.con, "s1")
    holder.add_session(holder.con, "s2")
    env = sessions_list(
        holder.root, "alpha", **_kw(tmp_path, SessionsCfg(allow_profiles=("alpha",)))
    )
    assert env["value"]["revision"] >= 2


def test_sessions_api_facade_is_bound_to_one_home(
    tmp_path: Path, home: Home, cfg: SessionsCfg
) -> None:
    home.add_session(home.con, "s1")
    api = SessionsApi(home=home.root, cfg=cfg, tmp_root=tmp_path / "tmp")
    env = api.list("alpha", read_at=1_767_000_500)
    assert env["state"] == "ok"
    assert env["value"]["count"] == 1


# --- ordering, filters, paging ------------------------------------------------------


def test_list_is_activity_desc_and_respects_order(
    tmp_path: Path, home: Home, cfg: SessionsCfg
) -> None:
    home.add_session(home.con, "old", started=BASE - 300, last=BASE - 300)
    home.add_session(home.con, "new", started=BASE, last=BASE)
    home.add_session(home.con, "mid-last", started=BASE - 1000, last=BASE - 100)

    desc = sessions_list(home.root, "alpha", **_kw(tmp_path, cfg, limit=10))
    assert [row["id"] for row in desc["value"]["sessions"]] == ["new", "mid-last", "old"]
    asc = sessions_list(home.root, "alpha", **_kw(tmp_path, cfg, limit=10, order="asc"))
    assert [row["id"] for row in asc["value"]["sessions"]] == ["old", "mid-last", "new"]


def test_list_pages_without_duplicates_or_loss(
    tmp_path: Path, home: Home, cfg: SessionsCfg
) -> None:
    for index in range(7):
        home.add_session(home.con, f"s{index:02d}", started=BASE + index, last=BASE + index)
    seen: list[str] = []
    cursor = None
    pages = 0
    while True:
        env = sessions_list(
            home.root, "alpha", **_kw(tmp_path, cfg, limit=3, cursor=cursor, order="asc")
        )
        assert env["state"] == "ok"
        seen.extend(row["id"] for row in env["value"]["sessions"])
        pages += 1
        if not env["value"]["has_more"]:
            break
        cursor = env["value"]["next_cursor"]
    assert pages == 3
    assert seen == [f"s{index:02d}" for index in range(7)]


def test_list_cursor_stable_against_concurrent_appends(
    tmp_path: Path, home: Home, cfg: SessionsCfg
) -> None:
    for index in range(4):
        home.add_session(home.con, f"s{index}", started=BASE + index, last=BASE + index)
    first = sessions_list(home.root, "alpha", **_kw(tmp_path, cfg, limit=2, order="asc"))
    assert [row["id"] for row in first["value"]["sessions"]] == ["s0", "s1"]
    # A new session lands between page 1 and page 2 (newest activity, so asc appends).
    home.add_session(home.con, "s-new", started=BASE + 99, last=BASE + 99)
    second = sessions_list(
        home.root,
        "alpha",
        **_kw(tmp_path, cfg, limit=2, cursor=first["value"]["next_cursor"], order="asc"),
    )
    assert [row["id"] for row in second["value"]["sessions"]] == ["s2", "s3"]
    third = sessions_list(
        home.root,
        "alpha",
        **_kw(tmp_path, cfg, limit=2, cursor=second["value"]["next_cursor"], order="asc"),
    )
    assert [row["id"] for row in third["value"]["sessions"]] == ["s-new"]


def test_list_filters_since_until_and_archived(
    tmp_path: Path, home: Home, cfg: SessionsCfg
) -> None:
    home.add_session(home.con, "ancient", started=BASE - 200_000, last=BASE - 200_000)
    home.add_session(home.con, "recent", started=BASE, last=BASE)
    home.add_session(home.con, "archived", started=BASE + 5, last=BASE + 5, archived=1)

    windowed = sessions_list(
        home.root, "alpha", **_kw(tmp_path, cfg, since=BASE - 60, until=BASE + 1)
    )
    assert [row["id"] for row in windowed["value"]["sessions"]] == ["recent"]

    with_archived = sessions_list(home.root, "alpha", **_kw(tmp_path, cfg, include_archived=True))
    assert {row["id"] for row in with_archived["value"]["sessions"]} == {
        "ancient",
        "recent",
        "archived",
    }
    assert with_archived["value"]["sessions"][0]["id"] == "archived"

    duration = sessions_list(home.root, "alpha", **_kw(tmp_path, cfg, since="24h"))
    assert [row["id"] for row in duration["value"]["sessions"]] == ["recent"]


def test_limit_clamps_and_reports_effective_limit(
    tmp_path: Path, home: Home, cfg: SessionsCfg
) -> None:
    home.add_session(home.con, "s1")
    env = sessions_list(home.root, "alpha", **_kw(tmp_path, cfg, limit=1000))
    assert env["value"]["limit"] == 100
    assert env["value"]["limit_requested"] == 1000
    assert env["value"]["truncated"] is True
    assert env["value"]["has_more"] is False


def test_limit_and_order_validation(tmp_path: Path, home: Home, cfg: SessionsCfg) -> None:
    home.add_session(home.con, "s1")
    assert sessions_list(home.root, "alpha", **_kw(tmp_path, cfg, limit=0))["code"] == "E_PARSE"
    assert (
        sessions_list(home.root, "alpha", **_kw(tmp_path, cfg, order="sideways"))["code"]
        == "E_PARSE"
    )
    assert (
        sessions_list(home.root, "alpha", **_kw(tmp_path, cfg, since="nonsense"))["code"]
        == "E_PARSE"
    )


# --- cursor failures ----------------------------------------------------------------


def test_undecodable_cursor_is_rejected(tmp_path: Path, home: Home, cfg: SessionsCfg) -> None:
    home.add_session(home.con, "s1")
    for bad in ("garbage", "!!!", "e30", ""):
        env = sessions_list(home.root, "alpha", **_kw(tmp_path, cfg, cursor=bad))
        assert env["state"] == "unknown"
        assert env["code"] == "E_CURSOR_INVALID"


def test_cursor_scope_mismatch_is_rejected(tmp_path: Path, home: Home, cfg: SessionsCfg) -> None:
    home.add_session(home.con, "s1", started=BASE, last=BASE)
    home.add_session(home.con, "s2", started=BASE + 1, last=BASE + 1)
    page = sessions_list(home.root, "alpha", **_kw(tmp_path, cfg, limit=1))
    cursor = page["value"]["next_cursor"]

    # same cursor, different filter fingerprint
    flipped = sessions_list(
        home.root, "alpha", **_kw(tmp_path, cfg, limit=1, cursor=cursor, order="asc")
    )
    assert flipped["code"] == "E_CURSOR_INVALID"
    # same cursor, different limit: limit is not part of the fingerprint
    other_limit = sessions_list(home.root, "alpha", **_kw(tmp_path, cfg, limit=5, cursor=cursor))
    assert other_limit["state"] == "ok"

    # a messages cursor cannot drive a sessions page
    home.add_message(home.con, "s1", "user", "hello")
    home.add_message(home.con, "s1", "user", "again")
    msgs = session_messages(home.root, "alpha", "s1", **_kw(tmp_path, cfg, limit=1))
    wrong_kind = sessions_list(
        home.root, "alpha", **_kw(tmp_path, cfg, cursor=msgs["value"]["next_cursor"])
    )
    assert wrong_kind["code"] == "E_CURSOR_INVALID"


def test_cursor_anchor_deleted_is_rejected(tmp_path: Path, home: Home, cfg: SessionsCfg) -> None:
    home.add_session(home.con, "s1", started=BASE, last=BASE)
    home.add_session(home.con, "s2", started=BASE + 1, last=BASE + 1)
    page = sessions_list(home.root, "alpha", **_kw(tmp_path, cfg, limit=1))
    home.con.execute("DELETE FROM sessions WHERE id = ?", (page["value"]["sessions"][0]["id"],))
    home.con.commit()
    env = sessions_list(
        home.root, "alpha", **_kw(tmp_path, cfg, limit=1, cursor=page["value"]["next_cursor"])
    )
    assert env["state"] == "unknown"
    assert env["code"] == "E_CURSOR_INVALID"
    assert "anchor" in env["reason"]


# --- messages -----------------------------------------------------------------------


def test_messages_page_asc_and_desc_symmetry(tmp_path: Path, home: Home, cfg: SessionsCfg) -> None:
    home.add_session(home.con, "s1")
    ids = [home.add_message(home.con, "s1", "user", f"m{index}") for index in range(5)]
    asc = _drain(
        lambda cursor=None: session_messages(
            home.root, "alpha", "s1", **_kw(tmp_path, cfg, limit=2, cursor=cursor, order="asc")
        )
    )
    desc = _drain(
        lambda cursor=None: session_messages(
            home.root, "alpha", "s1", **_kw(tmp_path, cfg, limit=2, cursor=cursor, order="desc")
        )
    )
    assert asc == ids
    assert desc == list(reversed(ids))


def test_messages_cursor_stable_against_concurrent_appends(
    tmp_path: Path, home: Home, cfg: SessionsCfg
) -> None:
    home.add_session(home.con, "s1")
    for index in range(4):
        home.add_message(home.con, "s1", "user", f"m{index}")
    first = session_messages(home.root, "alpha", "s1", **_kw(tmp_path, cfg, limit=2))
    assert _ids(first) == [1, 2]
    home.add_message(home.con, "s1", "user", "appended")
    second = session_messages(
        home.root,
        "alpha",
        "s1",
        **_kw(tmp_path, cfg, limit=2, cursor=first["value"]["next_cursor"]),
    )
    assert _ids(second) == [3, 4]
    third = session_messages(
        home.root,
        "alpha",
        "s1",
        **_kw(tmp_path, cfg, limit=2, cursor=second["value"]["next_cursor"]),
    )
    assert _ids(third) == [5]


def test_messages_anchor_deleted_is_rejected(tmp_path: Path, home: Home, cfg: SessionsCfg) -> None:
    home.add_session(home.con, "s1")
    for index in range(3):
        home.add_message(home.con, "s1", "user", f"m{index}")
    page = session_messages(home.root, "alpha", "s1", **_kw(tmp_path, cfg, limit=2))
    home.con.execute("DELETE FROM messages WHERE id = ?", (2,))
    home.con.commit()
    env = session_messages(
        home.root, "alpha", "s1", **_kw(tmp_path, cfg, limit=2, cursor=page["value"]["next_cursor"])
    )
    assert env["code"] == "E_CURSOR_INVALID"


def test_messages_unknown_session_is_not_found(
    tmp_path: Path, home: Home, cfg: SessionsCfg
) -> None:
    home.add_session(home.con, "s1")
    env = session_messages(home.root, "alpha", "missing", **_kw(tmp_path, cfg))
    assert env["state"] == "unknown"
    assert env["code"] == "E_NOT_FOUND"
    assert env["value"] is None


def test_messages_requires_session_id(tmp_path: Path, home: Home, cfg: SessionsCfg) -> None:
    home.add_session(home.con, "s1")
    env = session_messages(home.root, "alpha", "", **_kw(tmp_path, cfg))
    assert env["code"] == "E_PARSE"


def test_messages_role_and_time_filters(tmp_path: Path, home: Home, cfg: SessionsCfg) -> None:
    home.add_session(home.con, "s1")
    home.add_message(home.con, "s1", "user", "early", ts=BASE)
    home.add_message(home.con, "s1", "assistant", "middle", ts=BASE + 10)
    home.add_message(home.con, "s1", "tool", "late", ts=BASE + 20, tool_name="read_file")

    by_role = session_messages(home.root, "alpha", "s1", **_kw(tmp_path, cfg, role="assistant"))
    assert [row["content"] for row in by_role["value"]["messages"]] == ["middle"]

    windowed = session_messages(
        home.root, "alpha", "s1", **_kw(tmp_path, cfg, since=BASE + 5, until=BASE + 15)
    )
    assert [row["content"] for row in windowed["value"]["messages"]] == ["middle"]


def test_inactive_rows_are_pageable_but_hidden_by_default(
    tmp_path: Path, home: Home, cfg: SessionsCfg
) -> None:
    home.add_session(home.con, "s1")
    home.add_message(home.con, "s1", "user", "live")
    home.add_message(home.con, "s1", "user", "compacted away", active=0, compacted=1, compressed=1)

    default = session_messages(home.root, "alpha", "s1", **_kw(tmp_path, cfg))
    assert [row["content"] for row in default["value"]["messages"]] == ["live"]
    assert default["value"]["filters"]["include_inactive"] is False

    every = session_messages(home.root, "alpha", "s1", **_kw(tmp_path, cfg, include_inactive=True))
    assert [row["content"] for row in every["value"]["messages"]] == ["live", "compacted away"]
    flags = every["value"]["messages"][1]
    assert flags["active"] is False
    assert flags["compacted"] is True
    assert flags["synthetic"] is True


def test_tool_bodies_are_withheld_until_selected(
    tmp_path: Path, home: Home, cfg: SessionsCfg
) -> None:
    home.add_session(home.con, "s1")
    home.add_message(
        home.con,
        "s1",
        "tool",
        "HTTP 200 body: token=supersecretvalue",
        tool_name="fetch",
        tool_call_id="call_1",
    )
    default = session_messages(home.root, "alpha", "s1", **_kw(tmp_path, cfg))
    row = default["value"]["messages"][0]
    assert row["content"] is None
    assert row["content_withheld"] is True
    assert "supersecretvalue" not in json.dumps(default)

    selected = session_messages(home.root, "alpha", "s1", **_kw(tmp_path, cfg, tools="results"))
    body = selected["value"]["messages"][0]["content"]
    assert body is not None
    assert "REDACTED" in body
    assert "supersecretvalue" not in body

    errors_only = session_messages(home.root, "alpha", "s1", **_kw(tmp_path, cfg, tools="errors"))
    assert errors_only["value"]["messages"][0]["content"] is None


def test_tool_calls_are_summarized_and_capped(tmp_path: Path, home: Home, cfg: SessionsCfg) -> None:
    home.add_session(home.con, "s1")
    calls = json.dumps(
        [
            {
                "id": "call_9",
                "type": "function",
                "function": {
                    "name": "search",
                    "arguments": '{"q": "x", "api_key": "sk-abcdefghijklmnopqrstuv"}',
                },
            }
        ]
    )
    home.add_message(home.con, "s1", "assistant", "thinking", tool_calls=calls)
    row = session_messages(home.root, "alpha", "s1", **_kw(tmp_path, cfg))["value"]["messages"][0]
    summary = row["tool_calls"]
    assert summary["count"] == 1
    assert summary["calls"][0]["name"] == "search"
    assert summary["calls"][0]["id"] == "call_9"
    assert "sk-abcdefghijklmnopqrstuv" not in json.dumps(summary)
    assert "REDACTED" in summary["calls"][0]["args"]


def test_message_char_cap_truncates_and_cannot_be_raised(
    tmp_path: Path, home: Home, cfg: SessionsCfg
) -> None:
    home.add_session(home.con, "s1")
    home.add_message(home.con, "s1", "user", "x" * 5000)
    capped = SessionsCfg(allow_profiles=("alpha",), max_message_chars=100)
    row = session_messages(home.root, "alpha", "s1", **_kw(tmp_path, capped))["value"]["messages"][
        0
    ]
    assert row["content_truncated"] is True
    assert len(row["content"]) == 100

    # max_chars may lower the configured cap but never raise it
    lowered = session_messages(home.root, "alpha", "s1", **_kw(tmp_path, capped, max_chars=10))
    assert len(lowered["value"]["messages"][0]["content"]) == 10
    raised = session_messages(home.root, "alpha", "s1", **_kw(tmp_path, capped, max_chars=4000))
    assert lowered["value"]["filters"]["max_chars"] == 10
    assert raised["value"]["filters"]["max_chars"] == 100


def test_budget_trim_keeps_cursor_valid(tmp_path: Path, home: Home) -> None:
    home.add_session(home.con, "s1")
    ids = [home.add_message(home.con, "s1", "user", "y" * 300) for _ in range(12)]
    tight = SessionsCfg(allow_profiles=("alpha",), response_budget_bytes=2500)
    seen: list[int] = []
    cursor = None
    for _ in range(30):
        env = session_messages(
            home.root, "alpha", "s1", **_kw(tmp_path, tight, limit=12, cursor=cursor)
        )
        assert env["state"] == "ok"
        assert env["value"]["count"] >= 1
        seen.extend(_ids(env))
        if not env["value"]["has_more"]:
            break
        assert env["value"]["truncated"] is True
        cursor = env["value"]["next_cursor"]
    assert seen == ids


# --- redaction ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "secret",
    [
        "sk-proj-AbCdEfGhIjKlMnOpQrStUvWx",
        "ghp_abcdefghijklmnopqrstuvwxyz0123456789",
        "password=hunter2",
        "Authorization: Bearer abcdef1234567890",
    ],
)
def test_secrets_are_redacted_everywhere(
    tmp_path: Path, home: Home, cfg: SessionsCfg, secret: str
) -> None:
    home.add_session(home.con, "s1", title=f"title with {secret}")
    home.add_message(home.con, "s1", "user", f"body with {secret}")
    home.add_message(home.con, "s1", "tool", f"result with {secret}", tool_name="shell")

    listing = sessions_list(home.root, "alpha", **_kw(tmp_path, cfg))
    messages = session_messages(home.root, "alpha", "s1", **_kw(tmp_path, cfg, tools="results"))
    relations = session_relations(home.root, "alpha", "s1", **_kw(tmp_path, cfg))
    blob = json.dumps([listing, messages, relations])
    assert secret not in blob
    assert "REDACTED" in blob


# --- search -------------------------------------------------------------------------


def test_search_finds_terms_with_fts(tmp_path: Path, home: Home, cfg: SessionsCfg) -> None:
    home.add_session(home.con, "s1")
    home.add_session(home.con, "s2")
    home.add_message(home.con, "s1", "user", "the quick brown fox")
    home.add_message(home.con, "s2", "user", "a sleepy brown dog")
    home.add_message(home.con, "s2", "user", "nothing to see")

    env = session_search(home.root, "alpha", "brown", **_kw(tmp_path, cfg))
    assert env["state"] == "ok"
    assert env["value"]["engine"] == "messages_fts"
    assert env["value"]["count"] == 2
    assert {row["session_id"] for row in env["value"]["messages"]} == {"s1", "s2"}

    scoped = session_search(home.root, "alpha", "brown", **_kw(tmp_path, cfg, session="s1"))
    assert [row["content"] for row in scoped["value"]["messages"]] == ["the quick brown fox"]


def test_search_syntax_error_is_sanitized_not_fatal(
    tmp_path: Path, home: Home, cfg: SessionsCfg
) -> None:
    home.add_session(home.con, "s1")
    home.add_message(home.con, "s1", "user", "a AND unterminated quote sample")
    for query in ('a AND "unterminated', '"', "NEAR(", "*", "AND", "content:("):
        env = session_search(home.root, "alpha", query, **_kw(tmp_path, cfg))
        assert env["state"] == "ok", (query, env)
        assert env["value"]["query"] == query


def test_search_requires_query(tmp_path: Path, home: Home, cfg: SessionsCfg) -> None:
    home.add_session(home.con, "s1")
    assert session_search(home.root, "alpha", "   ", **_kw(tmp_path, cfg))["code"] == "E_PARSE"
    long_query = "x " * 200
    assert session_search(home.root, "alpha", long_query, **_kw(tmp_path, cfg))["code"] == "E_PARSE"


def test_search_cursor_is_scoped_to_query_and_session(
    tmp_path: Path, home: Home, cfg: SessionsCfg
) -> None:
    home.add_session(home.con, "s1")
    for index in range(4):
        home.add_message(home.con, "s1", "user", f"alpha term {index}")
    page = session_search(home.root, "alpha", "alpha", **_kw(tmp_path, cfg, limit=2))
    assert page["value"]["has_more"] is True
    cursor = page["value"]["next_cursor"]

    assert (
        session_search(home.root, "alpha", "alpha", **_kw(tmp_path, cfg, limit=2, cursor=cursor))[
            "state"
        ]
        == "ok"
    )
    assert (
        session_search(home.root, "alpha", "term", **_kw(tmp_path, cfg, limit=2, cursor=cursor))[
            "code"
        ]
        == "E_CURSOR_INVALID"
    )
    assert (
        session_search(
            home.root, "alpha", "alpha", **_kw(tmp_path, cfg, limit=2, cursor=cursor, role="user")
        )["code"]
        == "E_CURSOR_INVALID"
    )


def test_search_without_fts_reports_schema_mismatch(tmp_path: Path) -> None:
    holder = Home(tmp_path / "nofts")
    holder.build(fts=False)
    holder.add_session(holder.con, "s1")
    env = session_search(
        holder.root, "alpha", "anything", **_kw(tmp_path, SessionsCfg(allow_profiles=("alpha",)))
    )
    assert env["state"] == "unknown"
    assert env["code"] == "E_SCHEMA_MISMATCH"


# --- relations ----------------------------------------------------------------------


def test_relations_are_recorded_not_inferred(tmp_path: Path, home: Home, cfg: SessionsCfg) -> None:
    home.add_session(home.con, "parent", started=BASE, last=BASE)
    home.add_session(home.con, "child-a", started=BASE + 1, last=BASE + 1, parent="parent")
    home.add_session(home.con, "child-b", started=BASE + 2, last=BASE + 2, parent="parent")
    # Same title, same second, no recorded link: must never be guessed as a child.
    home.add_session(home.con, "lookalike", started=BASE + 1, last=BASE + 1, title="session")
    home.con.execute(
        "INSERT INTO async_delegations (delegation_id, origin_session, parent_session_id,"
        " state, dispatched_at, updated_at, origin_session_id)"
        " VALUES ('d1', 'child-a', 'child-a', 'completed', ?, ?, 'child-a')",
        (BASE, BASE),
    )
    home.con.execute(
        "INSERT INTO worker_executions (execution_id, session_id, kind, owner_epoch,"
        " generation, status, adoption_digest)"
        " VALUES ('w1', 'child-a', 'cron', 1, 1, 'running', 'x')"
    )
    home.con.execute(
        "INSERT INTO resumable_subagents (subagent_id, state, record_json, created_at, updated_at)"
        " VALUES ('sa1', 'paused', ?, ?, ?)",
        (json.dumps({"session_id": "child-a", "task": "z"}), BASE, BASE),
    )
    home.con.commit()

    parent_env = session_relations(home.root, "alpha", "parent", **_kw(tmp_path, cfg))
    assert parent_env["state"] == "ok"
    value = parent_env["value"]
    assert value["parent"] is None
    assert {row["id"] for row in value["children"]} == {"child-a", "child-b"}

    child_env = session_relations(home.root, "alpha", "child-a", **_kw(tmp_path, cfg))
    child = child_env["value"]
    assert child["parent"]["id"] == "parent"
    assert [row["delegation_id"] for row in child["delegations"]] == ["d1"]
    assert [row["execution_id"] for row in child["workers"]] == ["w1"]
    assert [row["subagent_id"] for row in child["subagents"]] == ["sa1"]
    assert child["sources"] == {
        "sessions": "ok",
        "async_delegations": "ok",
        "resumable_subagents": "ok",
        "worker_executions": "ok",
    }


def test_relations_against_missing_optional_tables(tmp_path: Path) -> None:
    holder = Home(tmp_path / "bare")
    con = holder.build()
    holder.add_session(con, "s1")
    con.execute("DROP TABLE async_delegations")
    con.execute("DROP TABLE worker_executions")
    con.execute("DROP TABLE resumable_subagents")
    con.commit()
    env = session_relations(
        holder.root, "alpha", "s1", **_kw(tmp_path, SessionsCfg(allow_profiles=("alpha",)))
    )
    assert env["state"] == "ok"
    assert env["value"]["sources"]["async_delegations"] == "missing"
    assert env["value"]["delegations"] == []


def test_relations_unknown_session(tmp_path: Path, home: Home, cfg: SessionsCfg) -> None:
    home.add_session(home.con, "s1")
    env = session_relations(home.root, "alpha", "nope", **_kw(tmp_path, cfg))
    assert env["code"] == "E_NOT_FOUND"


# --- schema drift and SQL hygiene ---------------------------------------------------


def test_missing_columns_report_schema_mismatch(tmp_path: Path) -> None:
    holder = Home(tmp_path / "drift")
    holder.build(minimal_messages=True, fts=False)
    holder.add_session(holder.con, "s1")
    con = holder.con
    con.execute(
        "INSERT INTO messages (session_id, role, content, timestamp) VALUES ('s1','user','x',?)",
        (BASE,),
    )
    con.commit()
    env = session_messages(
        holder.root, "alpha", "s1", **_kw(tmp_path, SessionsCfg(allow_profiles=("alpha",)))
    )
    assert env["state"] == "unknown"
    assert env["code"] == "E_SCHEMA_MISMATCH"
    missing = env["value"]["missing_columns"]["messages"]
    assert "absorbed_message_uids" in missing
    assert "display_order" in missing
    assert "messages:" in env["reason"]


def test_visible_columns_exclude_sensitive_fields() -> None:
    forbidden = {
        "system_prompt",
        "system_prompt_hash",
        "model_config",
        "origin_json",
        "cwd",
        "git_branch",
        "git_repo_root",
        "api_content",
        "reasoning",
        "reasoning_content",
        "reasoning_details",
    }
    assert forbidden.isdisjoint(SESSION_COLUMNS)
    assert forbidden.isdisjoint(MESSAGE_COLUMNS)


FORBIDDEN_COLUMNS = (
    "system_prompt",
    "model_config",
    "origin_json",
    "git_branch",
    "git_remote",
    "git_status",
    "git_head",
    "cwd",
)


def test_module_never_names_sensitive_columns_or_auth_files() -> None:
    """A substring scan, not exact-literal equality: appending one column to a SELECT
    literal (``_SESSION_SELECT + ", system_prompt"``) must fail this test.
    """
    source = Path(sessions.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    docstring = ast.get_docstring(tree, clean=False)
    literals = [
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and node.value is not docstring
    ]
    for name in FORBIDDEN_COLUMNS:
        offenders = [text for text in literals if name in text.lower()]
        assert not offenders, (name, offenders[:3])
    assert not any(re.search(r"SELECT\s+\*", text, re.IGNORECASE) for text in literals)
    assert not any("auth.json" in text or ".env" in text for text in literals)


def test_live_queries_never_reference_sensitive_columns(
    tmp_path: Path, home: Home, cfg: SessionsCfg, monkeypatch: pytest.MonkeyPatch
) -> None:
    home.add_session(home.con, "s1", parent=None)
    home.add_message(home.con, "s1", "user", "hello needle", ts=BASE)
    log: list[str] = []
    _spy_reads(monkeypatch, log)
    kw = _kw(tmp_path, cfg)
    sessions_list(home.root, "alpha", **kw)
    session_messages(home.root, "alpha", "s1", **kw)
    session_search(home.root, "alpha", "needle", **kw)
    session_relations(home.root, "alpha", "s1", **kw)
    statements = "\n".join(log).lower()
    assert "select" in statements
    for name in FORBIDDEN_COLUMNS:
        assert name not in statements, name


class RecordingConn:
    """Delegating proxy that records every statement sent to a real connection."""

    def __init__(self, conn: sqlite3.Connection, log: list[str]) -> None:
        self._conn = conn
        self._log = log

    def execute(self, sql: str, *args: Any) -> Any:
        self._log.append(sql)
        return self._conn.execute(sql, *args)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._conn, name)


def _spy_reads(monkeypatch: pytest.MonkeyPatch, log: list[str]) -> None:
    real_read_db = sessions.read_db

    def spy(path: Path, *, tmp_root: Any, **kwargs: Any) -> Any:
        read = real_read_db(path, tmp_root=tmp_root, **kwargs)
        if read.conn is not None:
            return dataclasses.replace(read, conn=RecordingConn(read.conn, log))
        return read

    monkeypatch.setattr(sessions, "read_db", spy)


def test_all_sql_is_read_only(
    tmp_path: Path, home: Home, cfg: SessionsCfg, monkeypatch: pytest.MonkeyPatch
) -> None:
    home.add_session(home.con, "s1")
    home.add_message(home.con, "s1", "user", "hello")
    log: list[str] = []
    _spy_reads(monkeypatch, log)
    try:
        sessions_list(home.root, "alpha", **_kw(tmp_path, cfg))
        session_messages(home.root, "alpha", "s1", **_kw(tmp_path, cfg))
        session_search(home.root, "alpha", "hello", **_kw(tmp_path, cfg))
        session_relations(home.root, "alpha", "s1", **_kw(tmp_path, cfg))
    finally:
        monkeypatch.undo()

    assert log
    for sql in log:
        head = sql.lstrip().split(None, 1)[0].upper()
        assert head in {"SELECT", "PRAGMA", "WITH"}, sql
        for verb in ("INSERT ", "UPDATE ", "DELETE ", "CREATE ", "DROP ", "ATTACH "):
            assert verb not in sql.upper(), sql


def test_query_only_is_set_on_every_handle(
    tmp_path: Path, home: Home, cfg: SessionsCfg, monkeypatch: pytest.MonkeyPatch
) -> None:
    home.add_session(home.con, "s1")
    log: list[str] = []
    _spy_reads(monkeypatch, log)
    try:
        sessions_list(home.root, "alpha", **_kw(tmp_path, cfg))
        session_messages(home.root, "alpha", "s1", **_kw(tmp_path, cfg))
        session_search(home.root, "alpha", "hello", **_kw(tmp_path, cfg))
        session_relations(home.root, "alpha", "s1", **_kw(tmp_path, cfg))
    finally:
        monkeypatch.undo()
    assert log.count("PRAGMA query_only = 1") == 4


# --- CLI wiring (the same facade M3b's MCP tools will call) --------------------------


def _write_config(tmp_path: Path, home: Path, allow: list[str]) -> Path:
    path = tmp_path / "fleetwatch.json"
    path.write_text(
        json.dumps({"homes": [str(home)], "sessions": {"allow_profiles": allow}}),
        encoding="utf-8",
    )
    return path


def test_cli_sessions_list_and_messages(
    tmp_path: Path, home: Home, capsys: pytest.CaptureFixture[str]
) -> None:
    home.add_session(home.con, "s1", title="demo")
    home.add_message(home.con, "s1", "user", "hello cli")
    config = _write_config(tmp_path, home.root, ["alpha"])

    assert main(["sessions", "list", "--config", str(config), "--profile", "alpha"]) == EXIT_OK
    listing = json.loads(capsys.readouterr().out)
    assert listing["state"] == "ok"
    assert listing["value"]["sessions"][0]["id"] == "s1"

    rc = main(
        [
            "sessions",
            "messages",
            "--config",
            str(config),
            "--profile",
            "alpha",
            "--session",
            "s1",
            "--json",
        ]
    )
    assert rc == EXIT_OK
    page = json.loads(capsys.readouterr().out)
    assert page["value"]["messages"][0]["content"] == "hello cli"

    assert (
        main(
            [
                "sessions",
                "relations",
                "--config",
                str(config),
                "--profile",
                "alpha",
                "--session",
                "s1",
            ]
        )
        == EXIT_OK
    )
    rel = json.loads(capsys.readouterr().out)
    assert rel["value"]["session"]["id"] == "s1"

    assert (
        main(
            ["sessions", "search", "--config", str(config), "--profile", "alpha", "--query", "cli"]
        )
        == EXIT_OK
    )
    found = json.loads(capsys.readouterr().out)
    assert found["value"]["count"] == 1


def test_cli_sessions_out_of_scope_profile_exits_partial(
    tmp_path: Path, home: Home, capsys: pytest.CaptureFixture[str]
) -> None:
    config = _write_config(tmp_path, home.root, [])
    rc = main(["sessions", "list", "--config", str(config), "--profile", "alpha", "--json"])
    assert rc == EXIT_PARTIAL
    env = json.loads(capsys.readouterr().out)
    assert env["code"] == "E_NOT_FOUND"


def test_cli_sessions_requires_one_home(
    tmp_path: Path, home: Home, capsys: pytest.CaptureFixture[str]
) -> None:
    config = tmp_path / "two.json"
    (home.root / "other").mkdir(parents=True, exist_ok=True)
    config.write_text(
        json.dumps({"homes": [str(home.root), str(home.root / "other")]}), encoding="utf-8"
    )
    rc = main(["sessions", "list", "--config", str(config), "--profile", "alpha"])
    assert rc == 4
    assert "exactly one HERMES_HOME" in capsys.readouterr().err


# --- relative windows must freeze at page 1 (review m3a-M1) -------------------------

#: ``_kw`` resolves ``read_at`` to ``BASE + 500``; a second page is fetched with the clock
#: deliberately moved, which is exactly what breaks a cursor whose fingerprint hashes the
#: *resolved* epoch instead of the requested spec.
LATER = 1_767_000_500 + 7_200


def _anchor_of(cursor: str) -> Any:
    import base64

    padded = cursor + "=" * (-len(cursor) % 4)
    return json.loads(base64.urlsafe_b64decode(padded))["a"]


def test_list_relative_since_window_is_frozen_across_pages(
    tmp_path: Path, home: Home, cfg: SessionsCfg
) -> None:
    for index in range(5):
        home.add_session(home.con, f"s{index}", started=BASE + index, last=BASE + index)
    first = sessions_list(home.root, "alpha", **_kw(tmp_path, cfg, limit=2, since="24h"))
    assert first["state"] == "ok"
    assert first["value"]["has_more"] is True
    second = sessions_list(
        home.root,
        "alpha",
        **_kw(
            tmp_path,
            cfg,
            limit=2,
            since="24h",
            cursor=first["value"]["next_cursor"],
            read_at=LATER,
        ),
    )
    assert second["state"] == "ok", second.get("code")
    # The window is page 1's window, not a re-resolved one.
    assert second["value"]["filters"]["since"] == first["value"]["filters"]["since"]
    assert [row["id"] for row in second["value"]["sessions"]] == ["s2", "s1"]

    # A different spec is still a different request.
    changed = sessions_list(
        home.root,
        "alpha",
        **_kw(tmp_path, cfg, limit=2, since="23h", cursor=first["value"]["next_cursor"]),
    )
    assert changed["code"] == "E_CURSOR_INVALID"


def test_list_relative_until_window_is_frozen_across_pages(
    tmp_path: Path, home: Home, cfg: SessionsCfg
) -> None:
    for offset in range(5):
        stamp = BASE - 9_000 + offset * 1_000
        home.add_session(home.con, f"s{offset}", started=stamp, last=stamp)
    first = sessions_list(home.root, "alpha", **_kw(tmp_path, cfg, limit=2, until="2h"))
    assert first["state"] == "ok"
    assert [row["id"] for row in first["value"]["sessions"]] == ["s2", "s1"]
    second = sessions_list(
        home.root,
        "alpha",
        **_kw(
            tmp_path,
            cfg,
            limit=2,
            until="2h",
            cursor=first["value"]["next_cursor"],
            read_at=LATER,
        ),
    )
    assert second["state"] == "ok", second.get("code")
    assert second["value"]["filters"]["until"] == first["value"]["filters"]["until"]
    # Rows 3 and 4 sit outside page 1's frozen window and must not appear late.
    assert [row["id"] for row in second["value"]["sessions"]] == ["s0"]
    assert second["value"]["has_more"] is False


def test_messages_relative_since_window_is_frozen_across_pages(
    tmp_path: Path, home: Home, cfg: SessionsCfg
) -> None:
    home.add_session(home.con, "s1")
    for index in range(5):
        home.add_message(home.con, "s1", "user", f"m{index}", ts=BASE + index)
    first = session_messages(home.root, "alpha", "s1", **_kw(tmp_path, cfg, limit=2, since="24h"))
    assert first["state"] == "ok"
    second = session_messages(
        home.root,
        "alpha",
        "s1",
        **_kw(
            tmp_path,
            cfg,
            limit=2,
            since="24h",
            cursor=first["value"]["next_cursor"],
            read_at=LATER,
        ),
    )
    assert second["state"] == "ok", second.get("code")
    assert second["value"]["filters"]["since"] == first["value"]["filters"]["since"]
    assert [row["content"] for row in second["value"]["messages"]] == ["m2", "m3"]


def test_messages_relative_until_window_is_frozen_across_pages(
    tmp_path: Path, home: Home, cfg: SessionsCfg
) -> None:
    home.add_session(home.con, "s1")
    for index in range(4):
        home.add_message(home.con, "s1", "user", f"m{index}", ts=BASE - 12_000 + index * 1_000)
    # read_at is BASE + 500, so "3h" freezes the window at BASE - 10_300: only m0 and m1.
    until = "3h"
    first = session_messages(home.root, "alpha", "s1", **_kw(tmp_path, cfg, limit=1, until=until))
    assert [row["content"] for row in first["value"]["messages"]] == ["m0"]
    second = session_messages(
        home.root,
        "alpha",
        "s1",
        **_kw(
            tmp_path,
            cfg,
            limit=3,
            until=until,
            cursor=first["value"]["next_cursor"],
            read_at=LATER,
        ),
    )
    assert second["state"] == "ok", second.get("code")
    assert [row["content"] for row in second["value"]["messages"]] == ["m1"]


def test_search_relative_since_window_is_frozen_across_pages(
    tmp_path: Path, home: Home, cfg: SessionsCfg
) -> None:
    home.add_session(home.con, "s1")
    for index in range(5):
        home.add_message(home.con, "s1", "user", f"needle {index}", ts=BASE + index)
    first = session_search(home.root, "alpha", "needle", **_kw(tmp_path, cfg, limit=2, since="24h"))
    assert first["state"] == "ok"
    second = session_search(
        home.root,
        "alpha",
        "needle",
        **_kw(
            tmp_path,
            cfg,
            limit=2,
            since="24h",
            cursor=first["value"]["next_cursor"],
            read_at=LATER,
        ),
    )
    assert second["state"] == "ok", second.get("code")
    assert second["value"]["filters"]["since"] == first["value"]["filters"]["since"]
    assert [row["content"] for row in second["value"]["messages"]] == ["needle 2", "needle 3"]


def test_search_relative_until_window_is_frozen_across_pages(
    tmp_path: Path, home: Home, cfg: SessionsCfg
) -> None:
    home.add_session(home.con, "s1")
    for index in range(4):
        home.add_message(
            home.con, "s1", "user", f"needle {index}", ts=BASE - 12_000 + index * 1_000
        )
    until = "3h"
    first = session_search(home.root, "alpha", "needle", **_kw(tmp_path, cfg, limit=1, until=until))
    assert [row["content"] for row in first["value"]["messages"]] == ["needle 0"]
    second = session_search(
        home.root,
        "alpha",
        "needle",
        **_kw(
            tmp_path,
            cfg,
            limit=3,
            until=until,
            cursor=first["value"]["next_cursor"],
            read_at=LATER,
        ),
    )
    assert second["state"] == "ok", second.get("code")
    assert [row["content"] for row in second["value"]["messages"]] == ["needle 1"]


def test_two_page_walk_over_relative_window_loses_nothing(
    tmp_path: Path, home: Home, cfg: SessionsCfg
) -> None:
    home.add_session(home.con, "walker", last=BASE + 50)
    expected = [
        home.add_message(home.con, "walker", "user", f"walk {index}", ts=BASE + index)
        for index in range(5)
    ]
    seen: list[int] = []
    cursor = None
    while True:
        env = session_messages(
            home.root,
            "alpha",
            "walker",
            **_kw(tmp_path, cfg, limit=2, since="24h", cursor=cursor, read_at=LATER),
        )
        assert env["state"] == "ok", env.get("code")
        seen.extend(row["id"] for row in env["value"]["messages"])
        if not env["value"]["has_more"]:
            break
        cursor = env["value"]["next_cursor"]
    assert seen == expected


# --- probe + budget trim must anchor on the last delivered row (review m3a-m1) ------


def test_probe_and_budget_trim_anchor_at_the_last_delivered_row(tmp_path: Path, home: Home) -> None:
    home.add_session(home.con, "s1")
    ids = [home.add_message(home.con, "s1", "user", "z" * 400) for _ in range(9)]
    tight = SessionsCfg(allow_profiles=("alpha",), response_budget_bytes=1_800)
    first = session_messages(home.root, "alpha", "s1", **_kw(tmp_path, tight, limit=6))
    count = first["value"]["count"]
    # Both mechanisms fire together: the probe row exists (9 > 6) and the budget forces a trim.
    assert 1 <= count < 6, count
    assert first["value"]["has_more"] is True
    assert first["value"]["truncated"] is True
    delivered = [row["id"] for row in first["value"]["messages"]]
    assert delivered == ids[:count]
    assert _anchor_of(first["value"]["next_cursor"]) == delivered[-1]

    seen = list(delivered)
    cursor = first["value"]["next_cursor"]
    for _ in range(20):
        env = session_messages(
            home.root, "alpha", "s1", **_kw(tmp_path, tight, limit=6, cursor=cursor)
        )
        assert env["state"] == "ok"
        seen.extend(row["id"] for row in env["value"]["messages"])
        if not env["value"]["has_more"]:
            break
        cursor = env["value"]["next_cursor"]
    assert seen == ids, "a probe/trim anchor on the withheld row would skip one"


# --- the fingerprint must bind every filter dimension (review m3a-m2) ---------------


def test_fingerprint_binds_every_list_filter(tmp_path: Path, home: Home, cfg: SessionsCfg) -> None:
    home.add_session(home.con, "s1", started=BASE, last=BASE)
    home.add_session(home.con, "s2", started=BASE + 1, last=BASE + 1)
    cursor = sessions_list(
        home.root, "alpha", **_kw(tmp_path, cfg, limit=1, since="24h", order="desc")
    )["value"]["next_cursor"]
    for flipped in (
        {"order": "asc", "since": "24h"},
        {"order": "desc", "since": "25h"},
        {"order": "desc", "since": "24h", "until": "1h"},
        {"order": "desc", "since": "24h", "include_archived": True},
    ):
        env = sessions_list(
            home.root, "alpha", **_kw(tmp_path, cfg, limit=1, cursor=cursor, **flipped)
        )
        assert env["code"] == "E_CURSOR_INVALID", flipped


def test_fingerprint_binds_every_message_filter(
    tmp_path: Path, home: Home, cfg: SessionsCfg
) -> None:
    home.add_session(home.con, "s1")
    home.add_message(home.con, "s1", "user", "one", ts=BASE)
    home.add_message(home.con, "s1", "user", "two", ts=BASE + 1)
    home.add_message(home.con, "s1", "assistant", "three", ts=BASE + 2)
    cursor = session_messages(
        home.root, "alpha", "s1", **_kw(tmp_path, cfg, limit=1, since="24h", role="user")
    )["value"]["next_cursor"]
    for flipped in (
        {"since": "24h", "role": "assistant"},
        {"since": "25h", "role": "user"},
        {"since": "24h", "role": "user", "until": "1h"},
        {"since": "24h", "role": "user", "include_inactive": True},
        {"since": "24h", "role": "user", "tools": "results"},
    ):
        env = session_messages(
            home.root, "alpha", "s1", **_kw(tmp_path, cfg, limit=1, cursor=cursor, **flipped)
        )
        assert env["code"] == "E_CURSOR_INVALID", flipped


def test_fingerprint_binds_every_search_filter(
    tmp_path: Path, home: Home, cfg: SessionsCfg
) -> None:
    home.add_session(home.con, "s1")
    home.add_message(home.con, "s1", "user", "needle one", ts=BASE)
    home.add_message(home.con, "s1", "user", "needle two", ts=BASE + 1)
    home.add_message(home.con, "s1", "assistant", "needle assistant", ts=BASE + 2)
    cursor = session_search(
        home.root, "alpha", "needle", **_kw(tmp_path, cfg, limit=1, since="24h", role="user")
    )["value"]["next_cursor"]
    for flipped in (
        {"query": "needle two", "since": "24h", "role": "user"},
        {"query": "needle", "since": "25h", "role": "user"},
        {"query": "needle", "since": "24h", "role": "assistant"},
        {"query": "needle", "since": "24h", "role": "user", "until": "1h"},
    ):
        env = session_search(
            home.root,
            "alpha",
            flipped.pop("query"),
            **_kw(tmp_path, cfg, limit=1, cursor=cursor, **flipped),
        )
        assert env["code"] == "E_CURSOR_INVALID", flipped


# --- has_absorbed must not count empty containers (review m3a-m6) -------------------


@pytest.mark.parametrize(
    ("stored", "expected"),
    [
        (None, False),
        ("", False),
        ("[]", False),
        ("{}", False),
        ("null", False),
        ("  [ ]  ", False),
        ('["m-1"]', True),
        ('{"m-1": 1}', True),
        ("m-1", True),
    ],
)
def test_has_absorbed_parses_the_stored_json(stored: Any, expected: bool) -> None:
    assert sessions._has_absorbed(stored) is expected


def test_has_absorbed_is_false_for_an_empty_stored_array(
    tmp_path: Path, home: Home, cfg: SessionsCfg
) -> None:
    home.add_session(home.con, "s1")
    home.add_message(home.con, "s1", "user", "plain", ts=BASE, absorbed="[]")
    home.add_message(home.con, "s1", "user", "folded", ts=BASE + 1, absorbed='["x"]')
    env = session_messages(home.root, "alpha", "s1", **_kw(tmp_path, cfg))
    flags = {row["content"]: row["has_absorbed"] for row in env["value"]["messages"]}
    assert flags == {"plain": False, "folded": True}
