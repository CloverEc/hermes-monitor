"""Ed25519 signing via the OPTIONAL ``cryptography`` extra.

The federation package is the only part of hermes-fleetwatch that needs a third-party
dependency.  The import is lazy and lives behind this module: when ``cryptography`` is
not installed every federation entry point raises ``E_FEDERATION_DISABLED`` and the
rest of core/plugin remains stdlib-only and unaffected.
"""

from __future__ import annotations

import base64
import hashlib
import importlib
import secrets
from dataclasses import dataclass
from typing import Any, Final

from .errors import FederationError

__all__ = [
    "KeyPair",
    "crypto_available",
    "disabled_reason",
    "fingerprint_public_key",
    "generate_keypair",
    "keypair_from_seed",
    "public_key_bytes",
    "public_key_b64url",
]

_ED25519_MODULE: Final = "cryptography.hazmat.primitives.asymmetric.ed25519"
_SERIALIZATION_MODULE: Final = "cryptography.hazmat.primitives.serialization"


def _load() -> tuple[Any, Any]:
    """Import cryptography lazily; raise E_FEDERATION_DISABLED when it is absent."""
    try:
        ed25519 = importlib.import_module(_ED25519_MODULE)
    except Exception as exc:  # ImportError, ModuleNotFoundError, broken install
        raise FederationError(
            "E_FEDERATION_DISABLED",
            "the optional 'cryptography' extra is not installed "
            "(pip install hermes-fleetwatch[federation])",
        ) from exc
    return ed25519, None


def crypto_available() -> bool:
    try:
        _load()
    except FederationError:
        return False
    return True


def disabled_reason() -> str | None:
    try:
        _load()
    except FederationError as exc:
        return exc.reason
    return None


def b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def b64url_decode(text: str) -> bytes:
    if not isinstance(text, str) or not text:
        raise ValueError("base64url value must be a non-empty string")
    if any(
        ch not in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_" for ch in text
    ):
        raise ValueError("invalid base64url characters")
    padded = text + "=" * ((4 - len(text) % 4) % 4)
    return base64.urlsafe_b64decode(padded.encode("ascii"))


def public_key_bytes(public_b64: str) -> bytes:
    raw = b64url_decode(public_b64)
    if len(raw) != 32:
        raise ValueError("Ed25519 public key must be 32 bytes")
    return raw


def public_key_b64url(raw: bytes) -> str:
    if len(raw) != 32:
        raise ValueError("Ed25519 public key must be 32 bytes")
    return b64url_encode(raw)


def fingerprint_from_raw(raw: bytes) -> str:
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def fingerprint_public_key(public_b64: str) -> str:
    return fingerprint_from_raw(public_key_bytes(public_b64))


@dataclass(frozen=True)
class KeyPair:
    """One Ed25519 keypair; private bytes are never serialized into wire messages."""

    private_bytes: bytes
    public_bytes: bytes

    @property
    def public_b64(self) -> str:
        return public_key_b64url(self.public_bytes)

    def sign(self, message: bytes) -> str:
        ed25519, _ = _load()
        key = ed25519.Ed25519PrivateKey.from_private_bytes(self.private_bytes)
        return b64url_encode(key.sign(message))

    def sign_bytes(self, message: bytes) -> bytes:
        ed25519, _ = _load()
        key = ed25519.Ed25519PrivateKey.from_private_bytes(self.private_bytes)
        return key.sign(message)

    def fingerprint(self) -> str:
        return fingerprint_from_raw(self.public_bytes)

    def private_b64(self) -> str:
        return b64url_encode(self.private_bytes)

    @classmethod
    def from_private_b64(cls, text: str) -> KeyPair:
        ed25519, _ = _load()
        raw = b64url_decode(text)
        if len(raw) != 32:
            raise ValueError("Ed25519 private seed must be 32 bytes")
        key = ed25519.Ed25519PrivateKey.from_private_bytes(raw)
        public = key.public_key().public_bytes_raw()
        return cls(private_bytes=raw, public_bytes=public)


def keypair_from_seed(seed: bytes) -> KeyPair:
    if len(seed) != 32:
        raise ValueError("seed must be 32 bytes")
    ed25519, _ = _load()
    key = ed25519.Ed25519PrivateKey.from_private_bytes(seed)
    return KeyPair(private_bytes=seed, public_bytes=key.public_key().public_bytes_raw())


def generate_keypair() -> KeyPair:
    return keypair_from_seed(secrets.token_bytes(32))


def verify_signature(public_b64: str, message: bytes, signature_b64: str) -> bool:
    """Verify an unpadded base64url Ed25519 signature; malformed input is False."""
    ed25519, _ = _load()
    try:
        raw_pub = public_key_bytes(public_b64)
        sig = b64url_decode(signature_b64)
        if len(sig) != 64:
            return False
        key = ed25519.Ed25519PublicKey.from_public_bytes(raw_pub)
        key.verify(sig, message)
        return True
    except Exception:
        return False
