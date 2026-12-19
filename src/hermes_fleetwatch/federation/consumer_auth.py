"""Dedicated mode-0600 consumer-auth file loader (contract delta §8).

No Hermes configuration, ``auth.json``, ``.env``, gateway, environment variable, keychain
or OS credential discovery is performed: the caller passes one explicit absolute path.
Every failure raises ``E_AUTH_CONFIG_INVALID`` with a generic, token-free reason.
"""

from __future__ import annotations

import json
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final
from urllib.parse import urlsplit

from .errors import FederationError
from .schemas import protocol_range

_CONSUMER_ID_RE: Final = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$")
_FINGERPRINT_RE: Final = re.compile(r"^(?:sha256:)?[0-9a-f]{16,128}$")
_EXACT_KEYS: Final = {
    "version",
    "hub_url",
    "hub_fingerprint",
    "consumer_id",
    "token",
    "protocol_versions",
}
_MAX_SIZE: Final = 16 * 1024


def _invalid(reason: str = "consumer auth configuration is invalid") -> FederationError:
    return FederationError("E_AUTH_CONFIG_INVALID", reason)


@dataclass(frozen=True)
class ConsumerAuth:
    hub_url: str
    hub_fingerprint: str
    consumer_id: str
    protocol_versions: tuple[str, str]
    token: str = ""

    def __repr__(self) -> str:  # never leak the token
        return (
            f"ConsumerAuth(hub_url={self.hub_url!r}, hub_fingerprint={self.hub_fingerprint!r}, "
            f"consumer_id={self.consumer_id!r}, protocol_versions={self.protocol_versions!r})"
        )

    __str__ = __repr__


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise _invalid()
        out[key] = value
    return out


def load_consumer_auth(path: str | Path, *, expected_uid: int | None = None) -> ConsumerAuth:
    """Validate and load one explicit consumer-auth file (mode exactly 0600)."""
    if not isinstance(path, (str, Path)):
        raise _invalid()
    text_path = str(path)
    if not text_path or not os.path.isabs(text_path):
        raise _invalid("consumer auth file path must be absolute")
    target = Path(text_path)
    try:
        st = os.lstat(target)
    except OSError as exc:
        raise _invalid("consumer auth file is missing or unreadable") from exc
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise _invalid("consumer auth path is not a regular file")
    if st.st_nlink != 1:
        raise _invalid()
    uid = os.geteuid() if expected_uid is None else expected_uid
    if st.st_uid != uid:
        raise _invalid("consumer auth file owner is invalid")
    if stat.S_IMODE(st.st_mode) != 0o600:
        raise _invalid("consumer auth file mode must be 0600")
    try:
        parent = os.lstat(target.parent)
    except OSError as exc:
        raise _invalid() from exc
    if not stat.S_ISDIR(parent.st_mode):
        raise _invalid()
    if stat.S_IMODE(parent.st_mode) & 0o022:
        raise _invalid("consumer auth parent directory is group- or world-writable")
    if st.st_size > _MAX_SIZE:
        raise _invalid("consumer auth file is too large")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(target, flags)
    except OSError as exc:
        raise _invalid() from exc
    try:
        fst = os.fstat(fd)
        if (fst.st_dev, fst.st_ino) != (st.st_dev, st.st_ino):
            raise _invalid()
        if stat.S_IMODE(fst.st_mode) != 0o600 or fst.st_uid != uid:
            raise _invalid()
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            raw = handle.read(_MAX_SIZE + 1)
    finally:
        if fd >= 0:
            os.close(fd)
    if len(raw) > _MAX_SIZE:
        raise _invalid("consumer auth file is too large")
    try:
        obj = json.loads(raw.decode("utf-8"), object_pairs_hook=_reject_duplicate_keys)
    except FederationError:
        raise
    except Exception as exc:
        raise _invalid("consumer auth file is not valid JSON") from exc
    if not isinstance(obj, dict) or set(obj) != _EXACT_KEYS:
        raise _invalid()
    version = obj.get("version")
    if isinstance(version, bool) or version != 1:
        raise _invalid("unsupported consumer auth version")
    hub_url = obj.get("hub_url")
    if not isinstance(hub_url, str) or not hub_url or len(hub_url) > 512:
        raise _invalid()
    try:
        parsed = urlsplit(hub_url)
    except ValueError as exc:
        raise _invalid() from exc
    if (
        parsed.scheme != "https"
        or not parsed.netloc
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or not parsed.path.startswith("/v1")
    ):
        raise _invalid()
    fingerprint = obj.get("hub_fingerprint")
    if not isinstance(fingerprint, str) or not _FINGERPRINT_RE.match(fingerprint):
        raise _invalid()
    consumer_id = obj.get("consumer_id")
    if not isinstance(consumer_id, str) or not _CONSUMER_ID_RE.match(consumer_id):
        raise _invalid()
    token = obj.get("token")
    if not isinstance(token, str):
        raise _invalid()
    token_bytes = token.encode("utf-8")
    if len(token_bytes) < 32 or len(token_bytes) > 512:
        raise _invalid()
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in token):
        raise _invalid()
    versions = obj.get("protocol_versions")
    try:
        pair = protocol_range(versions, "protocol_versions")
    except FederationError as exc:
        raise _invalid() from exc
    auth = ConsumerAuth(
        hub_url=hub_url,
        hub_fingerprint=fingerprint,
        consumer_id=consumer_id,
        protocol_versions=pair,
        token=token,
    )
    return auth


__all__ = ["ConsumerAuth", "load_consumer_auth"]
