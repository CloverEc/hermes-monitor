"""Redaction tests (DESIGN §7 invariant 2): scrub credentials, never mangle prose."""

from __future__ import annotations

import json

import pytest

from hermes_fleetwatch.core.redact import REDACTED, redact_obj, redact_text


@pytest.mark.parametrize(
    "secret",
    [
        "sk-abcdefghijklmnopqrstuvwx",
        "ghp_0123456789abcdefghijABCDEFGHIJ",
        "xoxb-1234567890-abcdefghij",
        "AKIAIOSFODNN7EXAMPLE",
    ],
)
def test_bare_token_shapes_are_replaced(secret: str) -> None:
    assert redact_text(f"token is {secret} ok") == f"token is {REDACTED} ok"


def test_bearer_header_keeps_scheme() -> None:
    assert redact_text("Authorization: Bearer abcdefghijklmnop") == (
        "Authorization: Bearer REDACTED"
    )
    assert redact_text("authorization: bearer abcdefghijklmnop") == (
        "authorization: bearer REDACTED"
    )


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("password=hunter2", "password=REDACTED"),
        ("passwd: hunter2", "passwd: REDACTED"),
        ("secret=topsecret", "secret=REDACTED"),
        ("token: abc123def", "token: REDACTED"),
        ("api_key=abc123", "api_key=REDACTED"),
        ("API-KEY=abc123", "API-KEY=REDACTED"),
        ("access_token=abc123", "access_token=REDACTED"),
        ("client_secret=abc123", "client_secret=REDACTED"),
    ],
)
def test_key_value_pairs_are_redacted(raw: str, expected: str) -> None:
    assert redact_text(raw) == expected


def test_json_pairs_keep_valid_syntax() -> None:
    raw = json.dumps({"password": "hunter2", "user": "ops"})
    scrubbed = redact_text(raw)
    assert "hunter2" not in scrubbed
    parsed = json.loads(scrubbed)
    assert parsed == {"password": REDACTED, "user": "ops"}


def test_normal_text_is_untouched() -> None:
    samples = [
        "Restart the gateway and check token refresh latency.",
        "Passwordless login is not supported.",
        "The secret loves company.",
        "sk-learn tutorials are unrelated.",
        "AKIA is just a prefix here.",
        "The api key rotation doc lives in ops/runbook.md.",
    ]
    for sample in samples:
        assert redact_text(sample) == sample


def test_redact_obj_recurses_into_dicts_lists_and_tuples() -> None:
    payload = {
        "error": "auth failed with token=abc123",
        "nested": {"list": ["password=hunter2", "fine"], "n": 5, "none": None},
        "tuple": ("secret=xyz",),
        "flag": True,
    }
    cleaned = redact_obj(payload)
    assert cleaned["error"] == "auth failed with token=REDACTED"
    assert cleaned["nested"]["list"] == ["password=REDACTED", "fine"]
    assert cleaned["nested"]["n"] == 5
    assert cleaned["nested"]["none"] is None
    assert cleaned["tuple"] == ["secret=REDACTED"]
    assert cleaned["flag"] is True


def test_redact_obj_leaves_non_string_scalars_alone() -> None:
    assert redact_obj(42) == 42
    assert redact_obj(None) is None
    assert redact_obj(3.5) == 3.5


def test_redact_idempotent() -> None:
    once = redact_text("password=hunter2")
    assert redact_text(once) == once


def test_url_userinfo_drops_only_the_password() -> None:
    """R-B4-3: DSNs and git remotes carry the password in the URL, not in a header."""
    assert redact_text("postgres://app:hunter2@db.internal:5432/app") == (
        f"postgres://app:{REDACTED}@db.internal:5432/app"
    )
    assert redact_text("https://oauth2:glpat123456@gitlab.com/group/repo.git") == (
        f"https://oauth2:{REDACTED}@gitlab.com/group/repo.git"
    )
    # The user part is identity, not secret; a port is not userinfo.
    assert redact_text("https://example.com:8443/path") == "https://example.com:8443/path"
    assert redact_text("ssh://git@github.com/org/repo") == "ssh://git@github.com/org/repo"


def test_basic_authorization_is_dropped() -> None:
    """R-B4-3: Basic carries user:pass in reversible base64."""
    assert redact_text("Authorization: Basic dXNlcjpwYXNzd29yZA==") == (
        f"Authorization: Basic {REDACTED}"
    )
    assert redact_text("proxy-authorization: basic YWxhZGRpbjpvcGVuc2VzYW1l") == (
        f"proxy-authorization: basic {REDACTED}"
    )


def test_bare_jwt_is_replaced() -> None:
    """R-B4-3: a JWT pasted anywhere (argv, env, log line) is a credential."""
    jwt = (
        "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9"
        ".eyJzdWIiOiIxMjM0NTY3ODkwIn0"
        ".dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U"
    )
    assert redact_text(f"curl -H 'x: {jwt}'") == f"curl -H 'x: {REDACTED}'"


@pytest.mark.parametrize(
    "prose",
    [
        "basic authentication is documented",
        "the bearer of this letter",
        "https://example.com/a:b@c is not a url",
        "eyJ is just a prefix here",
    ],
)
def test_new_rules_do_not_mangle_prose(prose: str) -> None:
    assert redact_text(prose) == prose
