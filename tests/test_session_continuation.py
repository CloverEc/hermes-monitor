"""FM-44: content continuation retrieval for ``fleet_session_messages`` (DESIGN §5.9 rule 7).

Every fixture here is synthetic. The fixtures build the same throw-away ``state.db`` the
M3a session tests use (``tests.test_sessions.Home``), never a live Hermes database.

The matrix mirrors QA MSG-01..12 plus the boundary cases the contract calls out. Test
names say "stored range" on purpose: this feature returns the full *stored* body in
chunks, which is not the same claim as recovering the original Telegram-sent message
(sent-vs-stored differences are out of scope and nothing here asserts them).
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

import hermes_fleetwatch
from hermes_fleetwatch.core import sessions
from hermes_fleetwatch.core.config import RedactionCfg, SessionsCfg
from hermes_fleetwatch.core.redact import REDACTED, redact_text
from hermes_fleetwatch.core.sessions import session_messages
from tests.test_sessions import BASE, Home

READ_AT = 1_767_000_500


# --- fixtures -----------------------------------------------------------------------


@pytest.fixture()
def home(tmp_path) -> Home:
    holder = Home(tmp_path / "home")
    con = holder.build()
    holder.add_session(con, "s1", started=BASE, last=BASE + 10, title="alpha")
    return holder


@pytest.fixture(autouse=True)
def _bind_home(home: Home) -> None:
    _ACTIVE["home"] = home


_ACTIVE: dict[str, Home] = {}


@pytest.fixture()
def cfg() -> SessionsCfg:
    return SessionsCfg(allow_profiles=("alpha",))


def _msg(home: Home, body: str | None, *, session: str = "s1", role: str = "user", **kw) -> int:
    con = home.con
    return home.add_message(con, session, role, body, ts=BASE + 1, **kw)


def _call(tmp_path, cfg: SessionsCfg, *, home: Home | None = None, **kw):
    base = {
        "home": (home if home is not None else _ACTIVE["home"]).root,
        "cfg": cfg,
        "tmp_root": str(tmp_path / "tmp"),
        "read_at": READ_AT,
        "profile": "alpha",
        "session": "s1",
    }
    base.update(kw)
    return session_messages(**base)


#: The public token domain, pinned as a contract: the implementation may not silently
#: change the tag (that would redefine the token basis without a version bump).
_TOKEN_DOMAIN = "fm44-redacted-v1"


def _token(public_body: str) -> str:
    """Expected token over the publishable (fully-redacted) body, per the contract."""
    material = (
        _TOKEN_DOMAIN.encode("ascii") + b"\x00" + public_body.encode("utf-8", "surrogatepass")
    )
    return hashlib.sha256(material).hexdigest()[:16]


def _collect(tmp_path, cfg: SessionsCfg, message: int, **kw) -> tuple[str, dict]:
    """Drain the whole stored range, asserting the pagination invariants on every step."""
    pieces: list[str] = []
    token = None
    offset = 0
    for _ in range(200):
        env = _call(
            tmp_path,
            cfg,
            message=message,
            content_offset=offset,
            content_token=token,
            **kw,
        )
        assert env["state"] == "ok", env
        value = env["value"]
        assert value["has_more_content"] is (value["next_content_offset"] is not None)
        assert value["content_complete"] is (not value["has_more_content"])
        assert value["content_offset"] == offset
        pieces.append(value["content_chunk"])
        if not value["has_more_content"]:
            return "".join(pieces), env
        assert value["next_content_offset"] > offset
        offset = value["next_content_offset"]
        token = value["content_token"]
    raise AssertionError("content continuation did not terminate")


# --- MSG-01/02/03: ordinary sizes ----------------------------------------------------


def test_msg01_short_body_is_one_complete_chunk(tmp_path, home: Home, cfg: SessionsCfg) -> None:
    body = "a" * 1000
    mid = _msg(home, body)
    env = _call(tmp_path, cfg, message=mid)
    assert env["state"] == "ok"
    value = env["value"]
    assert value["content_chunk"] == body
    assert value["content_complete"] is True
    assert value["has_more_content"] is False
    assert value["next_content_offset"] is None
    assert value["content_chars"] == 1000
    assert value["content_total_chars"] == 1000
    assert value["content_token"] == _token(body)
    assert len(value["content_token"]) == 16
    assert value["message"]["id"] == mid
    assert value["message"]["content"] is None
    assert value["message"]["content_withheld"] is False
    assert value["units"]["offset_unit"] == "utf-8-codepoint"
    assert value["units"]["offsets_into"] == "redacted_releasable_text"
    assert value["units"]["chunk_cap_chars"] == 4000
    assert value["units"]["response_budget_bytes"] == 65536


def test_msg02_body_under_cap_is_a_single_chunk(tmp_path, home: Home, cfg: SessionsCfg) -> None:
    body = "b" * 2500
    mid = _msg(home, body)
    env = _call(tmp_path, cfg, message=mid)
    value = env["value"]
    assert value["content_chunk"] == body
    assert value["content_limit"] == 4000
    assert value["has_more_content"] is False


def test_msg03_9500_char_body_pages_without_gaps_or_duplication(
    tmp_path, home: Home, cfg: SessionsCfg
) -> None:
    body = "".join(f"{i:04d}" for i in range(0, 2375))  # exactly 9500 chars
    assert len(body) == 9500
    mid = _msg(home, body)
    joined, last = _collect(tmp_path, cfg, mid)
    assert joined == body  # zero duplication, zero gap, exact redacted text
    assert last["value"]["content_chars"] <= 4000
    assert last["value"]["next_content_offset"] is None
    # At least three chunks at the 4000 cap.
    seen = 0
    offset = 0
    for _ in range(5):
        env = _call(tmp_path, cfg, message=mid, content_offset=offset)
        seen += 1
        if not env["value"]["has_more_content"]:
            break
        offset = env["value"]["next_content_offset"]
    assert seen >= 3


# --- MSG-04: code-point offsets ------------------------------------------------------


def test_msg04_japanese_emoji_markdown_offsets_are_code_points(
    tmp_path, home: Home, cfg: SessionsCfg
) -> None:
    body = "# 見出し\n\nこんにちは 😀🚀 **bold**\n\n- 項目1\n- 項目2\n\n`code` \U0001f9ea tail"
    mid = _msg(home, body)
    # Astral-plane characters are one code point each; a UTF-16 or byte model would
    # mis-slice here and produce lone surrogates or mangled emoji.
    assert len(body) < len(body.encode("utf-8"))
    joined, last = _collect(tmp_path, cfg, mid, content_limit=3)
    assert joined == body
    assert last["value"]["content_total_chars"] == len(body)


def test_msg04b_every_chunk_round_trips_as_utf8(tmp_path, home: Home, cfg: SessionsCfg) -> None:
    body = "😀" * 40 + "あ" * 40
    mid = _msg(home, body)
    offset = 0
    while True:
        env = _call(tmp_path, cfg, message=mid, content_offset=offset, content_limit=7)
        chunk = env["value"]["content_chunk"]
        # A code-point slice of valid text is always encodable: no split surrogate.
        assert chunk.encode("utf-8").decode("utf-8") == chunk
        if not env["value"]["has_more_content"]:
            break
        offset = env["value"]["next_content_offset"]
    joined, _ = _collect(tmp_path, cfg, mid, content_limit=7)
    assert joined == body


# --- MSG-05: revision change ---------------------------------------------------------


def test_msg05_revision_change_mid_stream_is_content_stale(
    tmp_path, home: Home, cfg: SessionsCfg
) -> None:
    mid = _msg(home, "c" * 100)
    first = _call(tmp_path, cfg, message=mid, content_offset=0, content_limit=10)
    token = first["value"]["content_token"]
    home.con.execute("UPDATE messages SET content = ? WHERE id = ?", ("d" * 120, mid))
    home.con.commit()

    stale = _call(tmp_path, cfg, message=mid, content_offset=10, content_token=token)
    assert stale["state"] == "stale"
    assert stale["code"] == "E_CONTENT_STALE"
    assert "restart from content_offset 0" in stale["reason"]
    value = stale["value"]
    assert "content_chunk" not in value
    assert "content_token" not in value
    assert value["message_id"] == mid
    # Restarting from 0 with a fresh token sees the new revision only.
    fresh = _call(tmp_path, cfg, message=mid)
    assert fresh["state"] == "ok"
    assert fresh["value"]["content_token"] != token
    assert fresh["value"]["content_chunk"] == "d" * 120


def test_msg05b_unchanged_content_keeps_the_same_token(
    tmp_path, home: Home, cfg: SessionsCfg
) -> None:
    mid = _msg(home, "stable")
    first = _call(tmp_path, cfg, message=mid)
    second = _call(
        tmp_path,
        cfg,
        message=mid,
        content_offset=0,
        content_token=first["value"]["content_token"],
    )
    assert second["state"] == "ok"
    assert second["value"]["content_token"] == first["value"]["content_token"]


# --- MSG-06/07: scoping and non-disclosure -------------------------------------------


def test_msg06_denied_profile_never_leaks_a_token(tmp_path, home: Home) -> None:
    """A denied profile is E_NOT_FOUND/state=unreachable: no token, no chunk, no body."""
    cfg = SessionsCfg(allow_profiles=("alpha",))
    denied = _call(tmp_path, cfg, profile="beta", session="s1", message=1)
    assert denied["state"] == "unreachable"
    assert denied["code"] == "E_NOT_FOUND"
    assert "content_token" not in json.dumps(denied)
    assert "content_chunk" not in json.dumps(denied)


def test_msg06b_denied_and_unknown_profile_are_byte_identical(tmp_path, home: Home) -> None:
    """QA-001: denial and absence are one shape (E_NOT_FOUND/state=unreachable).

    Nothing beyond the caller's own allowlist knowledge is observable: a name that is
    denied and a name that does not exist produce the same envelope, byte for byte.
    """
    cfg = SessionsCfg(allow_profiles=("alpha",))
    denied = _call(tmp_path, cfg, profile="beta", session="s1", message=1)
    unknown = _call(tmp_path, cfg, profile="does-not-exist", session="s1", message=1)
    assert denied == unknown


def test_msg07_cross_session_and_missing_ids_are_the_same_not_found(
    tmp_path, home: Home, cfg: SessionsCfg
) -> None:
    """Inside an allowed profile, message absence is E_NOT_FOUND/state=unknown.

    A message id from another session and an id that never existed share one shape, so
    the message lookup adds no existence signal on top of the allowlist gate.
    """
    home.add_session(home.con, "s2", started=BASE + 20, last=BASE + 30)
    other = _msg(home, "belongs to s2", session="s2")
    cross = _call(tmp_path, cfg, message=other, session="s1")
    missing = _call(tmp_path, cfg, message=10**6, session="s1")
    assert cross["state"] == "unknown"
    assert cross["code"] == "E_NOT_FOUND"
    # Byte-equal apart from the echoed id the caller supplied: no existence signal.
    assert {k: v for k, v in cross.items() if k != "reason"} == {
        k: v for k, v in missing.items() if k != "reason"
    }
    assert cross["reason"] == f"message {other} does not exist in session 's1'"
    assert missing["reason"] == "message 1000000 does not exist in session 's1'"
    assert "content_token" not in json.dumps(cross)
    # The same id reads fine in its own session: the id is real, the binding is not.
    own = _call(tmp_path, cfg, message=other, session="s2")
    assert own["state"] == "ok"
    assert own["value"]["content_chunk"] == "belongs to s2"


def test_msg07b_other_profile_message_id_is_indistinguishable(tmp_path) -> None:
    """A message id owned by another profile matches a never-existing id exactly."""
    alpha = Home(tmp_path / "cross")
    con = alpha.build()
    alpha.add_session(con, "s1", started=BASE, last=BASE + 10)
    alpha.add_session(con, "b1", started=BASE, last=BASE + 10, profile="beta")
    foreign = alpha.add_message(con, "b1", "user", "beta only", ts=BASE + 1)

    cfg = SessionsCfg(allow_profiles=("alpha", "beta"))
    cross = _call(tmp_path, cfg, home=alpha, message=foreign, session="s1")
    missing = _call(tmp_path, cfg, home=alpha, message=10**6, session="s1")
    assert cross["code"] == "E_NOT_FOUND"
    assert {k: v for k, v in cross.items() if k != "reason"} == {
        k: v for k, v in missing.items() if k != "reason"
    }
    assert "content_token" not in json.dumps(cross)


def test_msg07c_inactive_message_needs_the_flag(tmp_path, home: Home, cfg: SessionsCfg) -> None:
    """An inactive row stays E_NOT_FOUND/state=unknown until include_inactive is set."""
    mid = _msg(home, "compacted away", active=0)
    hidden = _call(tmp_path, cfg, message=mid)
    assert hidden["state"] == "unknown"
    shown = _call(tmp_path, cfg, message=mid, include_inactive=True)
    assert shown["state"] == "ok"
    assert shown["value"]["content_chunk"] == "compacted away"


# --- MSG-08: redact first, split second ----------------------------------------------


def test_msg08_secret_straddling_a_chunk_boundary_is_masked_before_split(
    tmp_path, home: Home, cfg: SessionsCfg
) -> None:
    secret = "sk-" + "A" * 24
    # Boundary lands in the middle of the credential when split raw.
    body = "x" * 26 + " " + secret + " TAIL"
    assert body.index(secret) < 32 < body.index(secret) + len(secret)
    mid = _msg(home, body)
    joined, _ = _collect(tmp_path, cfg, mid, content_limit=32)
    assert secret not in joined
    assert "A" * 24 not in joined
    assert REDACTED in joined
    assert joined.endswith(" TAIL")


def test_msg08b_secret_value_before_the_offset_is_still_redacted(
    tmp_path, home: Home, cfg: SessionsCfg
) -> None:
    # The key/value context lives entirely in chunk 0; a raw-slice approach that started
    # redacting at the offset would expose the value in chunk 1.
    body = "api_key=" + "S" * 40 + " tail"
    mid = _msg(home, body)
    first = _call(tmp_path, cfg, message=mid, content_offset=0, content_limit=8)
    assert first["value"]["content_chunk"] == "api_key="
    second = _call(
        tmp_path, cfg, message=mid, content_offset=8, content_token=first["value"]["content_token"]
    )
    assert second["value"]["content_chunk"] == "REDACTED tail"
    assert "S" * 40 not in joined_all(tmp_path, cfg, mid, content_limit=8)


def joined_all(tmp_path, cfg: SessionsCfg, mid: int, **kw) -> str:
    joined, _ = _collect(tmp_path, cfg, mid, **kw)
    return joined


def test_msg08c_path_shaped_secret_value_straddling_a_chunk_boundary_is_masked(
    tmp_path, home: Home, cfg: SessionsCfg
) -> None:
    body = "y" * 12 + " TOKEN=/Users/eleven/.ssh/deploy_key " + "z" * 30
    boundary = 30
    assert body.index("/Users") < boundary < body.index("/Users") + len("/Users/eleven")
    mid = _msg(home, body)
    joined, _ = _collect(tmp_path, cfg, mid, content_limit=boundary)
    assert "/Users/eleven" not in joined
    assert "deploy_key" not in joined
    assert REDACTED in joined


# --- MSG-09: tool bodies stay withheld ------------------------------------------------


def test_msg09_tool_body_is_withheld_with_no_chunk_or_token(
    tmp_path, home: Home, cfg: SessionsCfg
) -> None:
    mid = _msg(home, "TOOL OUTPUT sk-" + "B" * 24, role="tool", tool_name="terminal")
    env = _call(tmp_path, cfg, message=mid)
    assert env["state"] == "ok"
    assert env["code"] == "E_CONTENT_WITHHELD"
    value = env["value"]
    assert value["content_withheld"] is True
    assert "content_chunk" not in value
    assert "content_token" not in value
    assert "next_content_offset" not in value
    assert value["message"]["content_withheld"] is True
    assert value["message"]["content"] is None
    # Withheld precedes any token comparison: a caller-supplied token never gets the
    # chance to be judged (no stale oracle over a body it may not read).
    guarded = _call(tmp_path, cfg, message=mid, content_offset=4, content_token="0" * 16)
    assert guarded["code"] == "E_CONTENT_WITHHELD"
    assert guarded["state"] == "ok"
    assert "content_token" not in json.dumps(guarded)


def test_msg09b_tool_body_is_released_with_the_results_selector(
    tmp_path, home: Home, cfg: SessionsCfg
) -> None:
    mid = _msg(home, "TOOL OUTPUT", role="tool", tool_name="terminal")
    env = _call(tmp_path, cfg, message=mid, tools="results")
    assert env["state"] == "ok"
    assert env["value"]["content_chunk"] == "TOOL OUTPUT"


# --- MSG-10: validation happens before any database read ------------------------------


def test_msg10_invalid_combinations_are_rejected_before_any_db_read(
    tmp_path, home: Home, cfg: SessionsCfg, monkeypatch
) -> None:
    def bomb(*_args, **_kwargs):
        raise AssertionError("database opened before schema validation")

    monkeypatch.setattr(sessions, "_open_state", bomb)
    cases = [
        {"content_offset": 0},
        {"content_limit": 10},
        {"content_token": "abcdef12"},
        {"message": 1, "content_offset": -1},
        {"message": 1, "content_limit": 0},
        {"message": 1, "content_limit": True},
        {"message": 1, "content_offset": "0"},
        {"message": 0},
        {"message": "1"},
        {"message": 1, "content_token": "abcdef12"},
        {"message": 1, "content_token": "a" * 15},
        {"message": 1, "content_token": "a" * 17},
        {"message": 1, "content_token": "A" * 16},
        {"message": 1, "content_token": "NOT-HEX"},
        {"message": 1, "cursor": "eyJ2IjoxfQ"},
    ]
    for kwargs in cases:
        env = _call(tmp_path, cfg, **kwargs)
        assert env["code"] == "E_PARSE", kwargs
        assert env["state"] == "unknown", kwargs
        assert env["value"] is None, kwargs


def test_msg10d_short_token_prefix_is_rejected_and_full_mismatch_is_stale(
    tmp_path, home: Home, cfg: SessionsCfg
) -> None:
    """F3: only the exact 16-hex token is accepted; a real prefix is still E_PARSE."""
    body = "g" * 40
    mid = _msg(home, body)
    full = _token(body)
    assert len(full) == 16
    for short in (full[:8], full[:12], full[:15]):
        env = _call(tmp_path, cfg, message=mid, content_token=short)
        assert env["code"] == "E_PARSE", short
        assert env["state"] == "unknown", short
    stale = _call(tmp_path, cfg, message=mid, content_token="0" * 16)
    assert stale["code"] == "E_CONTENT_STALE"
    assert stale["state"] == "stale"
    fresh = _call(tmp_path, cfg, message=mid, content_token=full)
    assert fresh["code"] is None


@pytest.mark.parametrize(
    ("param", "value"),
    [("role", "user"), ("since", 1), ("until", 2), ("limit", 2), ("max_chars", 10)],
)
def test_msg13_row_page_arguments_are_rejected_with_message(
    tmp_path, home: Home, cfg: SessionsCfg, monkeypatch, param: str, value: Any
) -> None:
    """F9: continuation is fail-closed on row-page arguments, before any DB open."""

    def bomb(*_args, **_kwargs):
        raise AssertionError("database opened before continuation argument validation")

    monkeypatch.setattr(sessions, "_open_state", bomb)
    env = _call(tmp_path, cfg, message=1, **{param: value})
    assert env["code"] == "E_PARSE", param
    assert env["state"] == "unknown", param
    assert env["value"] is None, param
    assert param in env["reason"], param


def test_msg13b_order_is_vacuous_for_continuation(tmp_path, home: Home, cfg: SessionsCfg) -> None:
    """N4/F2R-1: a single-body continuation has one row, so ``order`` cannot change the outcome.

    Unlike role/since/until/limit/max_chars (rejected fail-closed because they would
    silently drop a filter the caller believed applied), ordering is provably vacuous
    here. Seeded over a REAL row (not the not-found path) and compared in full: the
    continuation value is a pure function of the row and arguments, so every key —
    chunk, token, offsets, revision — must be byte-identical across order variants.
    """
    mid = _msg(home, "x" * 9000)

    plain = _call(tmp_path, cfg, message=mid)
    asc = _call(tmp_path, cfg, message=mid, order="asc")
    desc = _call(tmp_path, cfg, message=mid, order="desc")
    assert plain["state"] == "ok" and plain["value"] is not None
    for other in (asc, desc):
        assert other["code"] == plain["code"]
        assert other["state"] == plain["state"]
        assert other["value"] == plain["value"]


def test_msg14_continuation_metadata_omits_tool_call_argument_previews(
    tmp_path, home: Home, cfg: SessionsCfg
) -> None:
    """F10: continuation keeps call identities but never previews their arguments."""
    calls = json.dumps(
        [
            {
                "id": "call-1",
                "type": "function",
                "function": {"name": "lookup", "arguments": '{"q": "' + "x" * 50 + '"}'},
            }
        ]
    )
    mid = _msg(home, "body", role="assistant", tool_calls=calls)
    env = _call(tmp_path, cfg, message=mid)
    metadata = env["value"]["message"]
    assert metadata["tool_calls"] == {"count": 1, "calls": [{"name": "lookup", "id": "call-1"}]}
    for key in ("id", "session_id", "role", "timestamp", "tool_calls"):
        assert key in metadata

    # The listing stays the metadata source, with its own capped argument preview.
    listing = _call(tmp_path, cfg)
    row = next(item for item in listing["value"]["messages"] if item["id"] == mid)
    assert "args" in row["tool_calls"]["calls"][0]
    assert row["tool_calls"]["calls"][0]["args"].startswith('{"q":')

    # An unparsable call blob has no args preview either, not even the raw fallback.
    broken = _msg(home, "body", role="assistant", tool_calls="not-json")
    fallback = _call(tmp_path, cfg, message=broken)["value"]["message"]["tool_calls"]
    assert fallback == {"count": None, "calls": []}


def test_msg10b_huge_content_limit_clamps_instead_of_erroring(
    tmp_path, home: Home, cfg: SessionsCfg
) -> None:
    mid = _msg(home, "e" * 5000)
    env = _call(tmp_path, cfg, message=mid, content_limit=10**9)
    assert env["state"] == "ok"
    assert env["value"]["content_limit"] == 4000
    assert len(env["value"]["content_chunk"]) == 4000
    assert env["value"]["has_more_content"] is True


def test_msg10c_lowered_max_message_chars_lowers_the_chunk_cap(tmp_path, home: Home) -> None:
    cfg = SessionsCfg(allow_profiles=("alpha",), max_message_chars=100)
    mid = _msg(home, "f" * 250)
    env = _call(tmp_path, cfg, message=mid, content_limit=4000)
    assert env["value"]["content_limit"] == 100
    assert env["value"]["content_chars"] == 100
    assert env["value"]["units"]["chunk_cap_chars"] == 100


# --- MSG-11: stored range vs sent original -------------------------------------------


def test_msg11_stored_range_is_not_the_original_sent_text(
    tmp_path, home: Home, cfg: SessionsCfg
) -> None:
    mid = _msg(home, "g" * 400)
    env = _call(tmp_path, cfg, message=mid)
    units = env["value"]["units"]
    assert units["retrieval_scope"] == (
        "full stored message body, not the original Telegram-sent text"
    )
    # The schema description carries the same caveat for clients that never read units.
    schema_path = Path(hermes_fleetwatch.__file__).parent / "schema/fleet_session_messages.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    assert "not the original Telegram-sent text" in schema["description"]


# --- MSG-12: the default listing is byte-identical -----------------------------------


def test_msg12_default_listing_is_byte_for_byte_unchanged(
    tmp_path, home: Home, cfg: SessionsCfg
) -> None:
    _msg(home, "one")
    _msg(home, "two")
    first = _call(tmp_path, cfg)
    second = _call(tmp_path, cfg, message=None)
    assert first["state"] == "ok"
    value = first["value"]
    assert set(value) == {
        "profile",
        "session",
        "limit",
        "limit_requested",
        "order",
        "revision",
        "filters",
        "count",
        "has_more",
        "truncated",
        "next_cursor",
        "messages",
    }
    assert value["messages"][0]["content"] == "one"
    assert json.dumps(first, sort_keys=True) == json.dumps(second, sort_keys=True)
    assert not any(key.startswith("content_") for key in value)


# --- extras: empty, tail, byte budget, invariants ------------------------------------


def test_empty_content_completes_immediately(tmp_path, home: Home, cfg: SessionsCfg) -> None:
    mid = _msg(home, "")
    env = _call(tmp_path, cfg, message=mid)
    value = env["value"]
    assert value["content_chunk"] == ""
    assert value["content_total_chars"] == 0
    assert value["content_complete"] is True
    assert value["has_more_content"] is False
    assert value["next_content_offset"] is None
    assert value["content_token"] == _token("")


def test_null_content_completes_immediately(tmp_path, home: Home, cfg: SessionsCfg) -> None:
    mid = _msg(home, None, role="assistant", tool_calls="[]")
    env = _call(tmp_path, cfg, message=mid)
    assert env["state"] == "ok"
    assert env["value"]["content_chunk"] == ""
    assert env["value"]["content_total_chars"] == 0


def test_offset_at_the_exact_tail_is_complete_with_null_next(
    tmp_path, home: Home, cfg: SessionsCfg
) -> None:
    body = "h" * 50
    mid = _msg(home, body)
    for offset in (50, 51, 10**6):
        env = _call(tmp_path, cfg, message=mid, content_offset=offset)
        value = env["value"]
        assert value["content_chunk"] == ""
        assert value["content_complete"] is True
        assert value["has_more_content"] is False
        assert value["next_content_offset"] is None
        assert value["content_offset"] == 50  # clamped to the tail


def test_byte_budget_clamps_the_chunk_without_splitting_a_code_point(tmp_path, home: Home) -> None:
    cfg = SessionsCfg(allow_profiles=("alpha",), response_budget_bytes=1024)
    body = "😀" * 600  # 2400 UTF-8 bytes; a 4000-char chunk would blow the budget
    mid = _msg(home, body)
    env = _call(tmp_path, cfg, message=mid, content_limit=4000)
    value = env["value"]
    size = len(json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8"))
    assert size <= 1024
    assert 0 < value["content_chars"] < 600
    assert value["has_more_content"] is True
    assert value["next_content_offset"] == value["content_chars"]
    chunk = value["content_chunk"]
    assert chunk == "😀" * len(chunk)  # a whole number of code points, no mangling
    joined, _ = _collect(tmp_path, cfg, mid, content_limit=4000)
    assert joined == body


def test_byte_budget_clamp_with_a_multibyte_tail_mixed_with_ascii(tmp_path, home: Home) -> None:
    cfg = SessionsCfg(allow_profiles=("alpha",), response_budget_bytes=1024)
    body = "a" * 300 + "あ" * 300
    mid = _msg(home, body)
    joined, last = _collect(tmp_path, cfg, mid, content_limit=4000)
    assert joined == body
    assert last["value"]["content_complete"] is True


def test_budget_exhaustion_returns_an_explicit_outcome_not_a_livelock(tmp_path, home: Home) -> None:
    """F1: metadata that alone exceeds the budget must not look like progress.

    Twenty calls with maximum-length ids/names keep the metadata far above 2 KiB while
    staying inside ``_summarize_calls``'s bound. At ``response_budget_bytes=2048`` not one
    body code point fits, so the response must carry the distinct budget code and a
    non-null ``next_content_offset``; the default 65536 budget is unaffected.
    """
    calls = json.dumps(
        [
            {
                "id": "c" * 120,
                "type": "function",
                "function": {"name": "n" * 80, "arguments": "{}"},
            }
            for _ in range(20)
        ]
    )
    body = "z" * 5000
    mid = _msg(home, body, role="assistant", tool_calls=calls)

    tight = SessionsCfg(allow_profiles=("alpha",), response_budget_bytes=2048)
    env = _call(tmp_path, tight, message=mid)
    value = env["value"]
    assert env["code"] == sessions.CONTENT_BUDGET_EXHAUSTED_CODE
    assert env["state"] == "ok"
    assert value["content_chunk"] == ""
    assert value["content_chars"] == 0
    assert value["has_more_content"] is True
    assert value["next_content_offset"] == value["content_offset"] == 0
    assert value["content_complete"] is False
    assert value["has_more_content"] is (value["next_content_offset"] is not None)
    assert "raise sessions.response_budget_bytes" in env["reason"]

    # The same row is fully servable at the shipped default budget.
    default = _call(tmp_path, SessionsCfg(allow_profiles=("alpha",)), message=mid)
    assert default["code"] is None
    assert default["state"] == "ok"
    assert default["value"]["content_chars"] == 4000
    assert default["value"]["has_more_content"] is True

    # Client-visible distinction: budget exhaustion is neither stale nor completion.
    stale = _call(tmp_path, tight, message=mid, content_token="0" * 16)
    assert stale["state"] == "stale"
    assert stale["code"] == "E_CONTENT_STALE"
    assert stale["value"] == {
        "profile": "alpha",
        "session": "s1",
        "message_id": mid,
        "content_offset": 0,
    }
    short = _msg(home, "done")
    complete = _call(tmp_path, tight, message=short)
    assert complete["code"] is None
    assert complete["value"]["content_complete"] is True
    assert complete["value"]["next_content_offset"] is None
    assert env["code"] not in {stale["code"], complete["code"]}


def test_token_tracks_the_redacted_representation(tmp_path, home: Home, cfg: SessionsCfg) -> None:
    """F2: the token covers the publishable body, never the raw stored row."""
    body = "prefix api_key=" + "T" * 30
    mid = _msg(home, body)
    env = _call(tmp_path, cfg, message=mid)
    value = env["value"]
    assert value["content_token"] == _token(value["content_chunk"])
    assert value["content_token"] != _token(body)  # raw row would be a different domain
    assert REDACTED in value["content_chunk"]
    assert value["content_total_chars"] == len(value["content_chunk"])


# --- F2: the token basis is the publishable representation ---------------------------


def test_f2_token_domain_tag_is_pinned_to_the_public_contract() -> None:
    assert sessions.CONTENT_TOKEN_DOMAIN == _TOKEN_DOMAIN


def test_f2_secret_only_change_publishes_identical_token_and_chunk(
    tmp_path, home: Home, cfg: SessionsCfg
) -> None:
    """R1: a difference redaction erases never reaches the token or public metadata."""
    shorter = _msg(home, "hello sk-" + "A" * 24 + " world")
    longer = _msg(home, "hello sk-" + "B" * 40 + " world")
    first = _call(tmp_path, cfg, message=shorter)
    second = _call(tmp_path, cfg, message=longer)
    assert first["state"] == second["state"] == "ok"
    assert first["value"]["content_token"] == second["value"]["content_token"]
    assert first["value"]["content_chunk"] == second["value"]["content_chunk"]
    assert first["value"]["content_total_chars"] == second["value"]["content_total_chars"]
    assert first["value"]["units"] == second["value"]["units"]
    # The only legitimately different metadata is row identity (two distinct rows).
    identity = {"id", "display_order", "message_uid"}
    assert {
        key: value for key, value in first["value"]["message"].items() if key not in identity
    } == {key: value for key, value in second["value"]["message"].items() if key not in identity}
    assert first["value"]["content_token"] == _token(first["value"]["content_chunk"])


def test_f2_visible_word_change_is_stale_at_a_later_offset(
    tmp_path, home: Home, cfg: SessionsCfg
) -> None:
    mid = _msg(home, "alpha beta gamma delta epsilon")
    first = _call(tmp_path, cfg, message=mid, content_offset=0, content_limit=6)
    token = first["value"]["content_token"]
    assert first["value"]["content_chunk"] == "alpha "
    home.con.execute(
        "UPDATE messages SET content = ? WHERE id = ?",
        ("alpha omega gamma delta epsilon", mid),
    )
    home.con.commit()
    # The first six characters are unchanged, but the publishable body is not: stale.
    stale = _call(tmp_path, cfg, message=mid, content_offset=6, content_token=token)
    assert stale["state"] == "stale"
    assert stale["code"] == "E_CONTENT_STALE"
    assert stale["value"]["content_offset"] == 0
    assert "content_chunk" not in stale["value"]
    assert "content_token" not in stale["value"]
    fresh = _call(tmp_path, cfg, message=mid)
    assert fresh["value"]["content_token"] != token
    assert fresh["value"]["content_chunk"].startswith("alpha omega")


def test_f2_redaction_policy_change_is_stale_at_a_later_offset(
    tmp_path, home: Home, cfg: SessionsCfg
) -> None:
    """R3: tightening redaction changes the public body, so the old token is stale."""
    body = "public hunter2 value stays readable here"
    mid = _msg(home, body)
    unmasked = _call(tmp_path, cfg, message=mid)
    token = unmasked["value"]["content_token"]
    assert "hunter2" in unmasked["value"]["content_chunk"]
    stricter = RedactionCfg(extra_patterns=(r"hunter2",))
    stale = _call(
        tmp_path,
        cfg,
        message=mid,
        content_offset=4,
        content_token=token,
        redaction=stricter,
    )
    assert stale["state"] == "stale"
    assert stale["code"] == "E_CONTENT_STALE"
    fresh = _call(tmp_path, cfg, message=mid, redaction=stricter)
    assert fresh["value"]["content_token"] != token
    assert "hunter2" not in fresh["value"]["content_chunk"]
    assert REDACTED in fresh["value"]["content_chunk"]


def test_f2_straddling_secret_concatenates_to_the_redacted_whole(
    tmp_path, home: Home, cfg: SessionsCfg
) -> None:
    secret = "sk-" + "Q" * 24
    body = "head " + secret + " tail"
    boundary = body.index(secret) + 5  # the split lands inside the credential
    mid = _msg(home, body)
    first = _call(tmp_path, cfg, message=mid, content_offset=0, content_limit=boundary)
    assert secret not in first["value"]["content_chunk"]
    assert "Q" * 24 not in first["value"]["content_chunk"]
    offset = first["value"]["next_content_offset"]
    assert offset == boundary
    second = _call(
        tmp_path,
        cfg,
        message=mid,
        content_offset=offset,
        content_token=first["value"]["content_token"],
    )
    joined = first["value"]["content_chunk"] + second["value"]["content_chunk"]
    assert joined == redact_text(body)
    assert secret not in joined
    # A different boundary must not change the bytes: the token/chunks cover one
    # redacted string, sliced only after masking.
    again, _ = _collect(tmp_path, cfg, mid, content_limit=7)
    assert again == joined


def test_f2_old_raw_basis_token_is_not_accepted_for_compatibility(
    tmp_path, home: Home, cfg: SessionsCfg
) -> None:
    body = "prefix api_key=" + "T" * 30
    mid = _msg(home, body)
    raw_basis = hashlib.sha256(body.encode("utf-8", "surrogatepass")).hexdigest()[:16]
    first = _call(tmp_path, cfg, message=mid, content_offset=0, content_limit=8)
    assert first["value"]["content_token"] != raw_basis
    stale = _call(tmp_path, cfg, message=mid, content_offset=8, content_token=raw_basis)
    assert stale["state"] == "stale"
    assert stale["code"] == "E_CONTENT_STALE"
    assert "content_chunk" not in stale["value"]
    assert "content_token" not in stale["value"]


def test_f2_empty_body_has_one_deterministic_token(tmp_path, home: Home, cfg: SessionsCfg) -> None:
    empty = _msg(home, "")
    null = _msg(home, None, role="assistant", tool_calls="[]")
    first = _call(tmp_path, cfg, message=empty)["value"]
    second = _call(tmp_path, cfg, message=null)["value"]
    assert first["content_token"] == second["content_token"] == _token("")
    assert len(first["content_token"]) == 16
    assert first["content_chunk"] == second["content_chunk"] == ""


def test_mutation_between_chunks_never_mixes_revisions(
    tmp_path, home: Home, cfg: SessionsCfg
) -> None:
    mid = _msg(home, "i" * 30)
    first = _call(tmp_path, cfg, message=mid, content_limit=10)
    token = first["value"]["content_token"]
    home.con.execute("UPDATE messages SET content = ? WHERE id = ?", ("j" * 30, mid))
    home.con.commit()
    stale = _call(tmp_path, cfg, message=mid, content_offset=10, content_token=token)
    assert stale["code"] == "E_CONTENT_STALE"
    # Even an offset past the new tail is refused while the token is stale: the caller
    # must restart, so no old-revision chunk can be spliced onto new-revision ones.
    tail = _call(tmp_path, cfg, message=mid, content_offset=10**6, content_token=token)
    assert tail["code"] == "E_CONTENT_STALE"


def test_unknown_message_reports_the_session_not_a_generic_empty(
    tmp_path, home: Home, cfg: SessionsCfg
) -> None:
    """A missing session is E_NOT_FOUND/state=unknown with the session in the reason."""
    env = _call(tmp_path, cfg, session="nope", message=1)
    assert env["state"] == "unknown"
    assert env["code"] == "E_NOT_FOUND"
    assert "does not exist in profile" in env["reason"]


def test_continuation_does_not_page_rows(tmp_path, home: Home, cfg: SessionsCfg) -> None:
    mid = _msg(home, "k" * 20)
    env = _call(tmp_path, cfg, message=mid)
    value = env["value"]
    assert "messages" not in value
    assert "next_cursor" not in value
    assert "has_more" not in value
    assert "truncated" not in value
