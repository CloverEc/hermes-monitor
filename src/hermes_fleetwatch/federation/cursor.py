"""v1.1 Hub continuation tokens (``fwq2``) per contract delta §9.

Tokens are HMAC-authenticated, bound to consumer/node/profile/board/request scope and
to expiry/deadline windows, and single-use via a replay callback.  This module is
stdlib-only and never performs implicit configuration discovery.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import stat
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

from .errors import FederationError
from .limits import (
    CLOCK_SKEW_S,
    CURSOR_MAX_CHAIN_S,
    CURSOR_MAX_NODE_CHARS,
    CURSOR_MAX_TOKEN_LEN,
    CURSOR_ROTATION_OVERLAP_S,
    CURSOR_TTL_S,
)
from .schemas import V11_LISTING_KINDS

PREFIX: Final = "fwq2"
_B64URL_RE: Final = re.compile(r"^[A-Za-z0-9_-]+$")
_HEX_RE: Final = re.compile(r"^[0-9a-f]+$")


def _invalid() -> FederationError:
    # Uniform shape/reason class for every cursor failure (no oracle).
    return FederationError("E_CURSOR_INVALID", "invalid continuation token")


def b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def b64url_decode(text: str) -> bytes:
    if not isinstance(text, str) or not text or not _B64URL_RE.match(text) or len(text) % 4 == 1:
        raise _invalid()
    try:
        return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except Exception as exc:  # pragma: no cover - defensive
        raise _invalid() from exc


def request_scope_hash(kind: str, params: Mapping[str, Any], limit: int) -> str:
    blob = json.dumps(
        {"kind": kind, "params": dict(params), "page_limit": int(limit)},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


@dataclass
class CursorKey:
    kid: str
    key: bytes
    state: str = "active"  # active | verify-only | retired


@dataclass
class CursorKeyring:
    """Hub cursor signing keyring with rotation and revocation."""

    keys: dict[str, CursorKey] = field(default_factory=dict)
    overlap_s: int = CURSOR_ROTATION_OVERLAP_S

    @classmethod
    def generate(cls) -> CursorKeyring:
        keyring = cls()
        keyring.add_key(secrets.token_hex(8), os.urandom(32), "active")
        return keyring

    def add_key(self, kid: str, key: bytes, state: str = "active") -> CursorKey:
        if not isinstance(kid, str) or not (8 <= len(kid) <= 32) or not _HEX_RE.match(kid):
            raise ValueError("cursor kid must be 8..32 lowercase hex chars")
        if not isinstance(key, bytes) or len(key) < 32:
            raise ValueError("cursor key must be at least 32 bytes")
        if state not in ("active", "verify-only", "retired"):
            raise ValueError("invalid cursor key state")
        if state == "active":
            for existing in self.keys.values():
                if existing.state == "active":
                    existing.state = "verify-only"
        entry = CursorKey(kid=kid, key=key, state=state)
        self.keys[kid] = entry
        return entry

    def active(self) -> CursorKey:
        active = [key for key in self.keys.values() if key.state == "active"]
        if len(active) != 1:
            self.add_key(secrets.token_hex(8), os.urandom(32), "active")
            active = [key for key in self.keys.values() if key.state == "active"]
        return active[0]

    def rotate(self) -> CursorKey:
        old = self.active()
        new = self.add_key(secrets.token_hex(8), os.urandom(32), "active")
        old.state = "verify-only"
        return new

    def retire(self, kid: str) -> None:
        entry = self.keys.get(kid)
        if entry is None:
            raise ValueError("unknown cursor key")
        entry.state = "retired"
        if not any(key.state == "active" for key in self.keys.values()):
            self.add_key(secrets.token_hex(8), os.urandom(32), "active")

    def revoke(self, kid: str) -> None:
        """Immediate revocation: all outstanding tokens with this kid fail closed."""
        entry = self.keys.pop(kid, None)
        if entry is None:
            raise ValueError("unknown cursor key")
        if not any(key.state == "active" for key in self.keys.values()):
            self.add_key(secrets.token_hex(8), os.urandom(32), "active")


def _consumer_key(key: CursorKey, consumer_id: str) -> bytes:
    material = ("fwq2-key\x00" + consumer_id).encode("utf-8")
    return hmac.new(key.key, material, hashlib.sha256).digest()


def _mac(key: CursorKey, consumer_id: str, encoded_payload: str) -> str:
    derived = _consumer_key(key, consumer_id)
    data = ("fwq2." + encoded_payload).encode("ascii")
    return hmac.new(derived, data, hashlib.sha256).hexdigest()


def issue_token(
    keyring: CursorKeyring,
    *,
    consumer_id: str,
    node_key: str,
    kind: str,
    params: Mapping[str, Any],
    limit: int,
    profile: str | None = None,
    board: str | None = None,
    node_cursor: str,
    now: int,
    cad: int | None = None,
) -> str:
    """Mint a fresh fwq2 token on a successful validated page with ``has_more``."""
    if kind not in V11_LISTING_KINDS:
        raise ValueError("fwq2 tokens only page v1.1 listing kinds")
    if (
        not isinstance(node_cursor, str)
        or not node_cursor
        or len(node_cursor) > CURSOR_MAX_NODE_CHARS
    ):
        raise ValueError("node cursor out of range")
    key = keyring.active()
    if cad is None:
        cad = now + CURSOR_MAX_CHAIN_S
    exp = min(now + CURSOR_TTL_S, cad)
    payload = {
        "v": 2,
        "kid": key.kid,
        "cid": consumer_id,
        "iat": now,
        "exp": exp,
        "cad": cad,
        "jti": secrets.token_hex(16),
        "n": node_key,
        "k": kind,
        "s": {
            "profile": profile,
            "board": board,
            "request": request_scope_hash(kind, params, limit),
        },
        "c": node_cursor,
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )
    encoded = b64url_encode(raw)
    mac = _mac(key, consumer_id, encoded)
    token = f"{PREFIX}.{encoded}.{mac}"
    if len(token) > CURSOR_MAX_TOKEN_LEN:
        raise ValueError("continuation token too long")
    return token


def _decode_strict(raw: bytes) -> dict[str, Any]:
    def _reject_dupes(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for key, value in pairs:
            if key in out:
                raise _invalid()
            out[key] = value
        return out

    try:
        obj = json.loads(raw.decode("utf-8"), object_pairs_hook=_reject_dupes)
    except FederationError:
        raise
    except Exception as exc:
        raise _invalid() from exc
    if not isinstance(obj, dict):
        raise _invalid()
    return obj


def verify_token(
    keyring: CursorKeyring,
    *,
    consumer_id: str,
    token: str,
    node_key: str,
    kind: str,
    params: Mapping[str, Any],
    limit: int,
    profile: str | None = None,
    board: str | None = None,
    now: int,
    replay_consume: Callable[[str, int], bool],
) -> tuple[str, dict[str, Any]]:
    """Verify a fwq2 token and return ``(node_cursor, payload)``.

    Consumes ``(consumer_id, jti)`` atomically before returning.  Any failure raises the
    same ``E_CURSOR_INVALID`` shape and never touches the node.
    """
    if not isinstance(token, str) or not token or len(token) > CURSOR_MAX_TOKEN_LEN:
        raise _invalid()
    parts = token.split(".")
    if len(parts) != 3 or parts[0] != PREFIX:
        raise _invalid()
    encoded, mac_hex = parts[1], parts[2]
    if not encoded or not _B64URL_RE.match(encoded):
        raise _invalid()
    if len(mac_hex) != 64 or not _HEX_RE.match(mac_hex):
        raise _invalid()
    # Peek kid from the unverified payload only to select a key; MAC is verified next.
    raw = b64url_decode(encoded)
    peek = _decode_strict(raw)
    kid = peek.get("kid")
    if not isinstance(kid, str):
        raise _invalid()
    key = keyring.keys.get(kid)
    if key is None or key.state not in ("active", "verify-only"):
        raise _invalid()
    expected = _mac(key, consumer_id, encoded)
    if not hmac.compare_digest(mac_hex, expected):
        raise _invalid()
    payload = _decode_strict(raw)
    exact = {"v", "kid", "cid", "iat", "exp", "cad", "jti", "n", "k", "s", "c"}
    if set(payload) != exact:
        raise _invalid()
    if payload.get("v") != 2 or isinstance(payload.get("v"), bool):
        raise _invalid()
    if payload.get("cid") != consumer_id:
        raise _invalid()
    iat, exp, cad = payload.get("iat"), payload.get("exp"), payload.get("cad")
    if any(isinstance(v, bool) or not isinstance(v, int) for v in (iat, exp, cad)):
        raise _invalid()
    assert isinstance(iat, int) and isinstance(exp, int) and isinstance(cad, int)
    if not (
        exp > iat and exp - iat <= CURSOR_TTL_S and cad >= exp and cad - iat <= CURSOR_MAX_CHAIN_S
    ):
        raise _invalid()
    if now > exp or now > cad:
        raise _invalid()
    jti = payload.get("jti")
    if not isinstance(jti, str) or len(jti) != 32 or not _HEX_RE.match(jti):
        raise _invalid()
    if payload.get("n") != node_key or payload.get("k") != kind:
        raise _invalid()
    scope = payload.get("s")
    if not isinstance(scope, dict) or set(scope) != {"profile", "board", "request"}:
        raise _invalid()
    if scope.get("profile") != profile or scope.get("board") != board:
        raise _invalid()
    if scope.get("request") != request_scope_hash(kind, params, limit):
        raise _invalid()
    node_cursor = payload.get("c")
    if (
        not isinstance(node_cursor, str)
        or not node_cursor
        or len(node_cursor) > CURSOR_MAX_NODE_CHARS
    ):
        raise _invalid()
    # Fresh expiry bounds successor tokens under the same chain deadline.
    try:
        consumed = replay_consume(jti, cad + CLOCK_SKEW_S)
    except Exception as exc:
        raise _invalid() from exc
    if not consumed:
        raise _invalid()
    return node_cursor, payload


def load_keyring_file(path: str | Path) -> CursorKeyring:
    """Load a mode-0600 cursor keyring file; strict, no discovery."""
    target = Path(path)
    if not target.is_absolute():
        raise ValueError("cursor keyring path must be absolute")
    try:
        st = os.lstat(target)
    except OSError as exc:
        raise ValueError("cursor keyring file is missing or unreadable") from exc
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
        raise ValueError("cursor keyring must be a regular file")
    if st.st_uid != os.geteuid() or stat.S_IMODE(st.st_mode) != 0o600:
        raise ValueError("cursor keyring must be owned by the process user with mode 0600")
    try:
        parent = os.lstat(target.parent)
    except OSError as exc:
        raise ValueError("cursor keyring file is unreadable") from exc
    if not stat.S_ISDIR(parent.st_mode) or stat.S_IMODE(parent.st_mode) & 0o022:
        raise ValueError("cursor keyring parent directory is group- or world-writable")
    if st.st_size > 16 * 1024:
        raise ValueError("cursor keyring file is too large")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(target, flags)
    except OSError as exc:
        raise ValueError("cursor keyring file is unreadable") from exc
    try:
        fst = os.fstat(fd)
        if (fst.st_dev, fst.st_ino) != (st.st_dev, st.st_ino):
            raise ValueError("cursor keyring changed while opening")
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            raw = handle.read(16 * 1024 + 1)
    finally:
        if fd >= 0:
            os.close(fd)
    if len(raw) > 16 * 1024:
        raise ValueError("cursor keyring file is too large")
    try:
        obj = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise ValueError("cursor keyring is not valid JSON") from exc
    if not isinstance(obj, dict) or obj.get("version") != 1 or set(obj) != {"version", "keys"}:
        raise ValueError("cursor keyring schema is invalid")
    entries = obj.get("keys")
    if not isinstance(entries, list) or not entries:
        raise ValueError("cursor keyring has no keys")
    keyring = CursorKeyring()
    for item in entries:
        if not isinstance(item, dict) or set(item) != {"kid", "key", "state"}:
            raise ValueError("cursor keyring entry is invalid")
        try:
            raw_key = b64url_decode(str(item["key"]))
        except FederationError as exc:
            raise ValueError("cursor keyring key encoding is invalid") from exc
        string_state = item["state"]
        if string_state not in ("active", "verify-only", "retired"):
            raise ValueError("cursor keyring state is invalid")
        keyring.add_key(str(item["kid"]), raw_key, string_state)
    if sum(1 for key in keyring.keys.values() if key.state == "active") > 1:
        raise ValueError("cursor keyring must have at most one active key")
    return keyring


def keyring_document(keyring: CursorKeyring) -> dict[str, Any]:
    """Serializable keyring document; callers decide whether it may leave memory."""
    return {
        "version": 1,
        "keys": [
            {"kid": key.kid, "key": b64url_encode(key.key), "state": key.state}
            for key in keyring.keys.values()
        ],
    }


def save_keyring_file(keyring: CursorKeyring, path: str | Path) -> None:
    """Atomically persist a cursor keyring with mode 0600 (explicit path only)."""
    target = Path(path)
    if not target.is_absolute():
        raise ValueError("cursor keyring path must be absolute")
    parent = target.parent
    try:
        parent_st = os.lstat(parent)
    except OSError as exc:
        raise ValueError("cursor keyring directory is missing or unreadable") from exc
    if not stat.S_ISDIR(parent_st.st_mode) or stat.S_IMODE(parent_st.st_mode) & 0o022:
        raise ValueError("cursor keyring parent directory is group- or world-writable")
    try:
        existing = os.lstat(target)
    except FileNotFoundError:
        existing = None
    except OSError as exc:
        raise ValueError("cursor keyring file is unreadable") from exc
    if existing is not None:
        if stat.S_ISLNK(existing.st_mode) or not stat.S_ISREG(existing.st_mode):
            raise ValueError("cursor keyring must be a regular file")
        if existing.st_uid != os.geteuid() or stat.S_IMODE(existing.st_mode) != 0o600:
            raise ValueError("cursor keyring must be owned by the process user with mode 0600")
    raw = json.dumps(keyring_document(keyring), sort_keys=True, separators=(",", ":")).encode(
        "utf-8"
    )
    if len(raw) > 16 * 1024:
        raise ValueError("cursor keyring file is too large")
    tmp = parent / f".{target.name}.{secrets.token_hex(8)}.tmp"
    fd = -1
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as handle:
            fd = -1
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, target)
        os.chmod(target, 0o600)
    except OSError as exc:
        raise ValueError("cursor keyring file could not be written") from exc
    finally:
        if fd >= 0:
            os.close(fd)
        try:
            os.unlink(tmp)
        except OSError:
            pass
