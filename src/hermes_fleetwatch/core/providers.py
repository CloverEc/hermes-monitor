"""Configured providers, role routes and the declared-unavailable limits surface (§6.6.4/§6.6.7).

FM-34b implements slices S4 and S5: ``fleet_providers`` lists what the *local configuration*
says each permitted profile is wired to, and ``fleet_provider_limits`` answers, in-band, that
Hermes persists no quota/limit source at all.

Three rules shape every field here:

* **Config only, section-scoped.** The reader parses ``model:``, ``providers:`` and
  ``delegation.backends.model_map.options`` and refuses every other top-level section without
  parsing it. It does not import YAML and it never resolves an environment variable.
* **Credential state is off-limits.** ``auth_method`` and ``credential_present`` are ``null``
  with ``NA_AUTH_NOT_OBSERVABLE`` / ``NA_CRED_NOT_OBSERVABLE`` (§6.6.8, §7). A credential-shaped
  config key is dropped by name — ``(key|token|secret|password|passwd|credential|auth|bearer|
  cookie)`` — and its value is never emitted, classified or counted as evidence.
* **No invented numbers.** ``fleet_provider_limits`` has no durable source (no limit/quota/
  budget/credit table exists in any local ``state.db``; the gateway keeps rate-limit state in
  process memory and ``plan_limits.py`` derives allotment from a live account snapshot), so
  every limit field is ``null`` with a closed ``NA_*`` token and the envelope is
  ``state: unknown`` + ``E_LIMITS_NOT_OBSERVABLE``. No external quota API is ever called.

Nothing here writes. ``base_url`` is reduced to ``host[:port]`` before it leaves the module:
userinfo, path, query and fragment are dropped.
"""

from __future__ import annotations

import os
import re
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final
from urllib.parse import urlsplit

from . import envelope
from .config import SessionsCfg
from .sessions import (
    _BadRequest,
    _extra_patterns,
    _fingerprint,
    _iso,
    _missing_columns,
    _payload_size,
    _profile_db,
    _Redactor,
)
from .sqlite_ro import columns_of
from .usage import (
    _budget,
    _check_revision,
    _decode_cursor,
    _encode_cursor,
    _ok_envelope,
    _open_profiles,
    _positive_int,
    _redacted_filters,
    _refusal,
    _scope_profiles,
)

__all__ = [
    "LIMITS_DEFAULT_LIMIT",
    "LIMITS_MAX_LIMIT",
    "LIMITS_NOT_OBSERVABLE_CODE",
    "LIMIT_FIELDS",
    "MAX_MODELS_PER_ROW",
    "PROVIDERS_DEFAULT_LIMIT",
    "PROVIDERS_MAX_LIMIT",
    "PROVIDER_NA_CODES",
    "SCOPES",
    "ProvidersApi",
    "fleet_provider_limits",
    "fleet_providers",
    "read_config_view",
]

#: Envelope signal names (§6.6.2 rule 1 payload keys in parens).
SIGNALS: Final[dict[str, str]] = {
    "providers": "fleet.providers",
    "limits": "fleet.provider_limits",
}

#: ``scope`` is a closed enum (§6.6.4); the order is the row sort order.
SCOPES: Final[tuple[str, ...]] = ("global", "profile", "provider_entry", "route")

#: Page sizes from the approved contract (§6.6.2 rule 7). Constants, not config keys.
PROVIDERS_DEFAULT_LIMIT: Final = 200
PROVIDERS_MAX_LIMIT: Final = 500
LIMITS_DEFAULT_LIMIT: Final = 200
LIMITS_MAX_LIMIT: Final = 500

#: ``models[]`` is capped per row (§6.6.4).
MAX_MODELS_PER_ROW: Final = 50

#: Every field a ``fleet_provider_limits`` row carries (§6.6.7), all ``null``.
LIMIT_FIELDS: Final[tuple[str, ...]] = (
    "requests_limit",
    "requests_remaining",
    "requests_reset_at",
    "tokens_limit",
    "tokens_remaining",
    "tokens_reset_at",
    "plan_id",
    "plan_renewal_at",
    "quota_basis",
    "source",
    "observed_at",
)

#: Fields whose absence is about a *plan*, not about a persisted counter.
_PLAN_FIELDS: Final[tuple[str, ...]] = ("plan_id", "plan_renewal_at")

#: The one envelope code this module may add (§6.6.8): limits exist nowhere on disk.
LIMITS_NOT_OBSERVABLE_CODE: Final = "E_LIMITS_NOT_OBSERVABLE"

#: Field-level ``why`` tokens used here, all from the §6.6.8 closed vocabulary.
PROVIDER_NA_CODES: Final[tuple[str, ...]] = (
    "NA_AUTH_NOT_OBSERVABLE",
    "NA_CRED_NOT_OBSERVABLE",
    "NA_LIMITS_NOT_PERSISTED",
    "NA_PLAN_NOT_PERSISTED",
    "NA_CONFIG_UNREADABLE",
    "NA_USAGE_NOT_COLLECTED",
    "NA_COST_UNPRICED",
)

#: Config keys that are never read as values (§6.6.9). Matched case-insensitively by name.
_CRED_KEY_RE: Final = re.compile(
    r"(key|token|secret|password|passwd|credential|auth|bearer|cookie)", re.IGNORECASE
)

#: Top-level sections the reader is allowed to parse; everything else is skipped unread.
_SECTIONS: Final[tuple[str, ...]] = ("model", "providers", "delegation")

#: Scalar keys kept from a ``model:`` block. Anything else in that block is ignored.
_MODEL_KEYS: Final[tuple[str, ...]] = ("provider", "default", "base_url")

#: Scalar keys kept from one ``providers.<name>`` entry.
_PROVIDER_KEYS: Final[tuple[str, ...]] = ("name", "api", "default_model", "base_url")

_KEY_RE: Final = re.compile(r"^(?P<key>[A-Za-z0-9_.\-/]+):(?P<value>.*)$")
_LOOPBACK_NAMES: Final = frozenset({"localhost", "::1"})


# --- config reader --------------------------------------------------------------------


@dataclass(frozen=True)
class _ProviderEntry:
    """One ``providers.<name>`` block, projected onto the fields §6.6.4 publishes."""

    name: str
    api: str | None = None
    default_model: str | None = None
    models: tuple[str, ...] | None = None
    base_url: str | None = None


@dataclass(frozen=True)
class _RouteEntry:
    """One ``delegation.backends.model_map.options[]`` item (``name`` is the role)."""

    role: str
    provider: str | None = None
    model: str | None = None


@dataclass(frozen=True)
class _ConfigView:
    """The non-secret projection of one ``config.yaml``."""

    path: Path
    exists: bool = False
    model_provider: str | None = None
    model_default: str | None = None
    model_base_url: str | None = None
    providers: tuple[_ProviderEntry, ...] = ()
    routes: tuple[_RouteEntry, ...] = ()
    #: Names of credential-shaped keys that were dropped (never their values).
    dropped_keys: tuple[str, ...] = ()
    error: str | None = None
    revision: int = 0

    @property
    def has_model_block(self) -> bool:
        return bool(self.model_provider or self.model_default or self.model_base_url)


def _tokenize(text: str) -> list[tuple[int, str]]:
    """Split ``text`` into ``(indent, content)`` pairs, dropping blanks and comments."""
    out: list[tuple[int, str]] = []
    for raw in text.splitlines():
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        stripped = raw.rstrip()
        indent = len(stripped) - len(stripped.lstrip(" "))
        out.append((indent, stripped[indent:]))
    return out


def _strip_comment(value: str) -> str:
    """Drop a trailing ``#`` comment that is outside quotes."""
    quote: str | None = None
    for index, char in enumerate(value):
        if quote is not None:
            if char == quote:
                quote = None
            continue
        if char in "\"'":
            quote = char
        elif char == "#" and (index == 0 or value[index - 1] in " \t"):
            return value[:index].rstrip()
    return value.strip()


def _scalar(raw: str) -> Any:
    """Parse one scalar: quoted string, bool, int, float, flow list, or raw text."""
    text = _strip_comment(raw)
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        return text[1:-1]
    if text.startswith("[") and text.endswith("]"):
        inner = text[1:-1].strip()
        if not inner:
            return []
        return [_scalar(part) for part in inner.split(",") if part.strip()]
    lowered = text.lower()
    if lowered in ("true", "yes", "on"):
        return True
    if lowered in ("false", "no", "off"):
        return False
    if re.fullmatch(r"-?\d+", text):
        return int(text)
    if re.fullmatch(r"-?\d+\.\d+", text):
        return float(text)
    return text


def _parse_map(
    lines: Sequence[tuple[int, str]],
    index: int,
    indent: int,
    dropped: list[str],
    prefix: str,
) -> tuple[dict[str, Any], int]:
    """Parse an indented mapping block; credential-shaped keys are dropped by name."""
    result: dict[str, Any] = {}
    while index < len(lines):
        pos, content = lines[index]
        if pos != indent or content.startswith("-"):
            break
        match = _KEY_RE.match(content)
        if match is None:
            index += 1
            continue
        key = match.group("key")
        rest = match.group("value").strip()
        index += 1
        child: Any = None
        if not _strip_comment(rest):
            if index < len(lines) and lines[index][0] > indent:
                child_indent = lines[index][0]
                if lines[index][1].startswith("-"):
                    child, index = _parse_list(
                        lines, index, child_indent, dropped, f"{prefix}.{key}"
                    )
                else:
                    child, index = _parse_map(
                        lines, index, child_indent, dropped, f"{prefix}.{key}"
                    )
        else:
            child = _scalar(rest)
        if _CRED_KEY_RE.search(key):
            # Never retain, compare or emit the value; record only the key path.
            dropped.append(f"{prefix}.{key}" if prefix else key)
            continue
        result[key] = child
    return result, index


def _parse_list(
    lines: Sequence[tuple[int, str]],
    index: int,
    indent: int,
    dropped: list[str],
    prefix: str,
) -> tuple[list[Any], int]:
    """Parse a ``- item`` block; items may be scalars or inline mappings."""
    items: list[Any] = []
    while index < len(lines):
        pos, content = lines[index]
        if pos != indent or not content.startswith("-"):
            break
        rest = content[1:].strip()
        index += 1
        if not rest:
            child: Any = None
            if index < len(lines) and lines[index][0] > indent:
                child_indent = lines[index][0]
                if lines[index][1].startswith("-"):
                    child, index = _parse_list(lines, index, child_indent, dropped, prefix)
                else:
                    child, index = _parse_map(lines, index, child_indent, dropped, prefix)
            items.append(child)
            continue
        match = _KEY_RE.match(rest)
        if match is None:
            items.append(_scalar(rest))
            continue
        # ``- key: value`` opens a mapping item; sibling keys sit deeper than the dash.
        item: dict[str, Any] = {}
        key = match.group("key")
        value = match.group("value").strip()
        if _strip_comment(value):
            if not _CRED_KEY_RE.search(key):
                item[key] = _scalar(value)
            else:
                dropped.append(f"{prefix}.{key}")
        elif index < len(lines) and lines[index][0] > indent:
            child, index = _parse_map(lines, index, lines[index][0], dropped, f"{prefix}.{key}")
            if not _CRED_KEY_RE.search(key):
                item[key] = child
            else:
                dropped.append(f"{prefix}.{key}")
        if index < len(lines) and lines[index][0] > indent:
            extra, index = _parse_map(lines, index, lines[index][0], dropped, prefix)
            item.update(extra)
        items.append(item)
    return items, index


def read_config_view(config_path: Path, *, include_routes: bool = True) -> _ConfigView:
    """Project one ``config.yaml`` onto the non-secret §6.6.4 fields.

    Only ``model:``, ``providers:`` and ``delegation.backends.model_map.options`` are
    parsed; every other top-level section is skipped without being parsed. Credential-shaped
    keys are dropped and only their *names* are recorded.
    """
    try:
        text = config_path.read_text(encoding="utf-8")
        stat = config_path.stat()
    except FileNotFoundError:
        return _ConfigView(path=config_path)
    except (OSError, UnicodeDecodeError) as exc:
        return _ConfigView(
            path=config_path,
            exists=True,
            error=f"config.yaml unreadable ({type(exc).__name__})",
        )

    lines = _tokenize(text)
    sections: dict[str, Any] = {}
    dropped: list[str] = []
    index = 0
    while index < len(lines):
        pos, content = lines[index]
        match = _KEY_RE.match(content)
        if pos != 0 or match is None:
            index += 1
            continue
        key = match.group("key")
        rest = match.group("value").strip()
        end = index + 1
        while end < len(lines) and lines[end][0] > 0:
            end += 1
        if key in _SECTIONS:
            block = lines[index + 1 : end]
            parsed: Any
            if _strip_comment(rest):
                parsed = _scalar(rest)
            elif block:
                if block[0][1].startswith("-"):
                    parsed, _ = _parse_list(block, 0, block[0][0], dropped, key)
                else:
                    parsed, _ = _parse_map(block, 0, block[0][0], dropped, key)
            else:
                parsed = None
            sections[key] = parsed
        index = end

    model = sections.get("model")
    model_provider = model_default = model_base_url = None
    if isinstance(model, Mapping):
        model_provider = _str_or_none(model.get("provider"))
        model_default = _str_or_none(model.get("default"))
        model_base_url = _str_or_none(model.get("base_url"))

    entries: list[_ProviderEntry] = []
    providers = sections.get("providers")
    if isinstance(providers, Mapping):
        for raw_name, raw_entry in providers.items():
            name = str(raw_name)
            if not isinstance(raw_entry, Mapping):
                entries.append(_ProviderEntry(name=name))
                continue
            models_value = raw_entry.get("models")
            models: tuple[str, ...] | None = None
            if isinstance(models_value, list):
                cleaned = [
                    str(item)
                    for item in models_value
                    if isinstance(item, (str, int, float)) and str(item).strip()
                ]
                models = tuple(cleaned[:MAX_MODELS_PER_ROW])
            entries.append(
                _ProviderEntry(
                    name=name,
                    api=_str_or_none(raw_entry.get("api")),
                    default_model=_str_or_none(raw_entry.get("default_model")),
                    models=models,
                    base_url=_str_or_none(raw_entry.get("base_url")),
                )
            )

    routes: list[_RouteEntry] = []
    options = _options_block(sections.get("delegation")) if include_routes else None
    if isinstance(options, list):
        for item in options:
            if not isinstance(item, Mapping):
                continue
            role = _str_or_none(item.get("name"))
            if role is None:
                continue
            routes.append(
                _RouteEntry(
                    role=role,
                    provider=_str_or_none(item.get("provider")),
                    model=_str_or_none(item.get("model")),
                )
            )

    return _ConfigView(
        path=config_path,
        exists=True,
        model_provider=model_provider,
        model_default=model_default,
        model_base_url=model_base_url,
        providers=tuple(entries),
        routes=tuple(routes),
        dropped_keys=tuple(dropped),
        revision=int(getattr(stat, "st_mtime_ns", 0)),
    )


def _options_block(delegation: Any) -> Any:
    """Return ``delegation.backends.model_map.options`` or ``None`` without reading siblings."""
    if not isinstance(delegation, Mapping):
        return None
    backends = delegation.get("backends")
    if not isinstance(backends, Mapping):
        return None
    model_map = backends.get("model_map")
    if not isinstance(model_map, Mapping):
        return None
    return model_map.get("options")


def _str_or_none(value: Any) -> str | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str) and value.strip():
        return value
    return None


# --- endpoint reduction ---------------------------------------------------------------


def _endpoint(base_url: str | None) -> tuple[str | None, bool | None]:
    """Reduce ``base_url`` to ``host[:port]`` and measure whether the host is loopback.

    Userinfo, path, query and fragment are dropped here and never reach a payload (§6.6.4,
    §6.6.9). A value without a scheme is treated as a bare authority.
    """
    if not base_url:
        return None, None
    text = base_url.strip()
    if "//" not in text:
        text = "//" + text
    try:
        parts = urlsplit(text)
        host = parts.hostname
        port = parts.port
    except ValueError:
        return None, None
    if not host:
        return None, None
    rendered = f"[{host}]" if ":" in host else host
    if port is not None:
        rendered = f"{rendered}:{port}"
    return rendered, _is_loopback(host)


def _is_loopback(host: str) -> bool:
    bare = host.strip("[]").lower()
    return bare in _LOOPBACK_NAMES or bare.startswith("127.")


# --- observed usage -------------------------------------------------------------------

_OBSERVED_COLUMNS: Final[tuple[str, ...]] = (
    "billing_provider",
    "billing_mode",
    "model",
    "api_call_count",
    "last_seen",
    "cost_source",
)

_OBSERVED_SQL: Final = (
    "SELECT billing_provider, SUM(COALESCE(api_call_count, 0)), MAX(last_seen),"
    " billing_mode, model, cost_source"
    " FROM session_model_usage GROUP BY billing_provider, billing_mode, model, cost_source"
)


@dataclass
class _Seen:
    """What the usage ledger actually recorded for one provider inside one profile."""

    modes: set[str] = field(default_factory=set)
    models: set[str] = field(default_factory=set)
    calls: int = 0
    last_seen: float | None = None
    sources: set[str] = field(default_factory=set)


@dataclass(frozen=True)
class ProvidersApi:
    """Facade bound to one HERMES home, mirroring :class:`~core.usage.UsageApi`."""

    home: Path
    cfg: SessionsCfg
    redaction: Any = None
    tmp_root: Path | None = None

    def providers(self, **kwargs: Any) -> dict[str, Any]:
        return fleet_providers(
            self.home,
            cfg=self.cfg,
            redaction=self.redaction,
            tmp_root=self.tmp_root,
            **kwargs,
        )

    def limits(self, **kwargs: Any) -> dict[str, Any]:
        return fleet_provider_limits(
            self.home,
            cfg=self.cfg,
            redaction=self.redaction,
            **kwargs,
        )


def _load_seen(conn: sqlite3.Connection) -> dict[str, _Seen]:
    """Group observed ledger rows by ``billing_provider`` (empty provider is unattributed)."""
    seen: dict[str, _Seen] = {}
    for provider, calls, last_seen, mode, model, source in conn.execute(_OBSERVED_SQL):
        name = str(provider or "")
        if not name:
            continue
        entry = seen.setdefault(name, _Seen())
        entry.calls += int(calls or 0)
        if last_seen is not None:
            stamp = float(last_seen)
            entry.last_seen = stamp if entry.last_seen is None else max(entry.last_seen, stamp)
        if mode:
            entry.modes.add(str(mode))
        if model:
            entry.models.add(str(model))
        if source and str(source) not in ("", "none"):
            entry.sources.add(str(source))
    return seen


def _pricing_versions(conn: sqlite3.Connection) -> dict[str, set[str]]:
    """``sessions.pricing_version`` per provider, only where the column is present."""
    versions: dict[str, set[str]] = {}
    if not columns_of(conn, "sessions"):
        return versions
    if _missing_columns(conn, "sessions", ("billing_provider", "pricing_version")):
        return versions
    try:
        rows = conn.execute(
            "SELECT billing_provider, pricing_version FROM sessions"
            " WHERE pricing_version IS NOT NULL AND pricing_version != ''"
        )
    except sqlite3.Error:
        return versions
    for provider, version in rows:
        name = str(provider or "")
        if not name or not version:
            continue
        versions.setdefault(name, set()).add(str(version))
    return versions


def _usage_revision(conn: sqlite3.Connection) -> int:
    """Cheap change detector: ledger high-water rowid, or 0 when the table is absent."""
    if not columns_of(conn, "session_model_usage"):
        return 0
    try:
        row = conn.execute("SELECT COALESCE(MAX(rowid), 0) FROM session_model_usage").fetchone()
    except sqlite3.Error:
        return 0
    return int(row[0]) if row is not None else 0


# --- rows -----------------------------------------------------------------------------


def _redact_text(value: str | None, redact: _Redactor) -> str | None:
    if value is None:
        return None
    return str(redact(value))


def _row(
    *,
    profile: str | None,
    scope: str,
    role: str | None = None,
    provider: str | None = None,
    model: str | None = None,
    default_model: str | None = None,
    models: Sequence[str] | None = None,
    api: str | None = None,
    base_url: str | None = None,
    seen: _Seen | None,
    versions: set[str] | None,
    redact: _Redactor,
    why: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    endpoint_host, endpoint_is_loopback = _endpoint(base_url)
    reasons: dict[str, str] = {
        "auth_method": "NA_AUTH_NOT_OBSERVABLE",
        "credential_present": "NA_CRED_NOT_OBSERVABLE",
    }
    observed: dict[str, Any] | None = None
    if seen is None:
        reasons["observed"] = "NA_USAGE_NOT_COLLECTED"
    else:
        observed = {
            "billing_modes": sorted(_redact_text(mode, redact) or "" for mode in seen.modes),
            "models_seen": sorted(_redact_text(name, redact) or "" for name in seen.models),
            "api_calls": seen.calls,
            "last_seen": _iso(seen.last_seen) if seen.last_seen is not None else None,
        }
        if seen.last_seen is None:
            reasons["observed.last_seen"] = "NA_USAGE_NOT_COLLECTED"
    pricing: dict[str, Any] | None = None
    if seen is not None and seen.sources:
        pricing = {
            "cost_source": sorted(_redact_text(item, redact) or "" for item in seen.sources),
            "pricing_versions": sorted(versions or ()),
        }
    else:
        reasons["pricing"] = "NA_COST_UNPRICED"
    reasons.update(why or {})
    return {
        "profile": profile,
        "scope": scope,
        "role": _redact_text(role, redact),
        "provider": _redact_text(provider, redact),
        "model": _redact_text(model, redact),
        "default_model": _redact_text(default_model, redact),
        "models": [_redact_text(item, redact) for item in models] if models is not None else None,
        "api": _redact_text(api, redact),
        "endpoint_host": endpoint_host,
        "endpoint_is_loopback": endpoint_is_loopback,
        "auth_method": None,
        "credential_present": None,
        "observed": observed,
        "pricing": pricing,
        "why": reasons,
    }


def _unreadable_row(profile: str | None, scope: str, view: _ConfigView) -> dict[str, Any]:
    """One row that carries no config facts because the block could not be read (§6.6.8)."""
    return {
        "profile": profile,
        "scope": scope,
        "role": None,
        "provider": None,
        "model": None,
        "default_model": None,
        "models": None,
        "api": None,
        "endpoint_host": None,
        "endpoint_is_loopback": None,
        "auth_method": None,
        "credential_present": None,
        "observed": None,
        "pricing": None,
        "why": {
            "provider": "NA_CONFIG_UNREADABLE",
            "auth_method": "NA_AUTH_NOT_OBSERVABLE",
            "credential_present": "NA_CRED_NOT_OBSERVABLE",
            "observed": "NA_USAGE_NOT_COLLECTED",
            "pricing": "NA_COST_UNPRICED",
            "config": view.error or "NA_CONFIG_UNREADABLE",
        },
    }


def _view_rows(
    name: str,
    view: _ConfigView,
    *,
    seen: Mapping[str, _Seen],
    versions: Mapping[str, set[str]],
    redact: _Redactor,
    include_routes: bool,
) -> list[dict[str, Any]]:
    """Turn one config view into row dicts, in the §6.6.4 row-per-scope shape."""
    if view.error is not None:
        return [_unreadable_row(None if name == "default" else name, "profile", view)]
    rows: list[dict[str, Any]] = []
    if view.has_model_block:
        scope = "global" if name == "default" else "profile"
        rows.append(
            _row(
                profile=None if scope == "global" else name,
                scope=scope,
                provider=view.model_provider,
                model=view.model_default,
                base_url=view.model_base_url,
                seen=seen.get(view.model_provider or ""),
                versions=versions.get(view.model_provider or ""),
                redact=redact,
            )
        )
    for entry in view.providers:
        rows.append(
            _row(
                profile=name,
                scope="provider_entry",
                provider=entry.name,
                default_model=entry.default_model,
                models=list(entry.models) if entry.models is not None else None,
                api=entry.api,
                base_url=entry.base_url,
                seen=seen.get(entry.name),
                versions=versions.get(entry.name),
                redact=redact,
            )
        )
    if include_routes:
        for route in view.routes:
            rows.append(
                _row(
                    profile=name,
                    scope="route",
                    role=route.role,
                    provider=route.provider,
                    model=route.model,
                    seen=seen.get(route.provider or ""),
                    versions=versions.get(route.provider or ""),
                    redact=redact,
                )
            )
    return rows


def _sort_key(row: Mapping[str, Any]) -> tuple[str, str, str, str, str]:
    """Total order over rows; every component is a string so it can round-trip in a cursor."""
    scope = str(row.get("scope") or "")
    rank = SCOPES.index(scope) if scope in SCOPES else len(SCOPES)
    return (
        str(row.get("profile") or ""),
        f"{rank:02d}",
        str(row.get("provider") or ""),
        str(row.get("model") or ""),
        str(row.get("role") or ""),
    )


def _anchor_key(raw: Any) -> tuple[str, str, str, str, str]:
    """Validate a provider/limits cursor anchor: five ``string|null`` components."""
    if not isinstance(raw, list) or len(raw) != 5:
        raise _BadRequest("cursor anchor is not a provider key", code="E_CURSOR_INVALID")
    parts: list[str] = []
    for part in raw:
        if part is None:
            parts.append("")
        elif isinstance(part, str):
            parts.append(part)
        else:
            raise _BadRequest("cursor anchor has a non-string component", code="E_CURSOR_INVALID")
    return (parts[0], parts[1], parts[2], parts[3], parts[4])


def _page(
    rows: list[dict[str, Any]],
    *,
    anchor: tuple[str, str, str, str, str] | None,
    limit: int,
    direction: str = "asc",
) -> tuple[list[dict[str, Any]], bool]:
    if anchor is not None:
        rows = [row for row in rows if _sort_key(row) > anchor]
    page = rows[:limit]
    return page, len(rows) > limit


def _paginate_value(
    value: dict[str, Any],
    key_field: str,
    *,
    budget: int,
    kind: str,
    fingerprint: str,
    revision: int,
    limit: int,
    limit_requested: int | None,
    clamped: bool,
    has_more: bool,
) -> tuple[bool, bool]:
    """Apply the 64 KiB budget (§6.6.2 rule 8) and fill ``pagination``.

    Rows are dropped tail-first so a page never contains a partial row; ``truncated`` and a
    fresh ``next_cursor`` disclose the cut. Returns ``(trimmed, has_more)``.
    """
    trimmed = False
    while _payload_size(value) > budget and len(value[key_field]) > 1:
        value[key_field].pop()
        trimmed = True
        has_more = True
    rows: list[dict[str, Any]] = value[key_field]
    pagination = value["pagination"]
    pagination["limit"] = limit
    pagination["limit_requested"] = limit_requested
    pagination["clamped"] = clamped
    pagination["order"] = "asc"
    pagination["group_by"] = None
    pagination["count"] = len(rows)
    pagination["has_more"] = has_more
    pagination["truncated"] = trimmed
    pagination["next_cursor"] = None
    pagination["revision"] = revision
    if rows and has_more:
        anchor = _sort_key(rows[-1])
        pagination["next_cursor"] = _encode_cursor(
            kind=kind,
            anchor=list(anchor),
            order="asc",
            fingerprint=fingerprint,
            group_by=None,
            until=None,
            revision=revision,
        )
    if trimmed and not rows:
        pagination["has_more"] = False
    return trimmed, has_more


# --- fleet_providers ------------------------------------------------------------------


def fleet_providers(
    home: str | os.PathLike[str],
    *,
    cfg: SessionsCfg | None = None,
    redaction: Any = None,
    profile: str | None = None,
    profiles: Sequence[str] | None = None,
    include_routes: bool = True,
    provider: str | None = None,
    limit: int | None = None,
    cursor: str | None = None,
    tmp_root: str | os.PathLike[str] | None = None,
    read_at: int | None = None,
) -> dict[str, Any]:
    """List configured providers and role routes for permitted profiles only (§6.6.4)."""
    signal = SIGNALS["providers"]
    conf = cfg or SessionsCfg()
    redact = _Redactor(_extra_patterns(redaction))
    carried: tuple[float | None, int] = (None, -1)
    anchor: tuple[str, str, str, str, str] | None = None

    try:
        scope = _scope_profiles(conf, profile, profiles)
        eff_limit, clamped = _positive_int(
            limit, param="limit", default=PROVIDERS_DEFAULT_LIMIT, maximum=PROVIDERS_MAX_LIMIT
        )
        if not isinstance(include_routes, bool):
            raise _BadRequest("include_routes must be a boolean")
        if provider is not None and (not isinstance(provider, str) or not provider):
            raise _BadRequest("provider must be a non-empty string")
        filters = {
            "profiles": sorted(scope),
            "provider": provider,
            "include_routes": include_routes,
        }
        fingerprint = _fingerprint(filters)
        if cursor is not None:
            raw_anchor, carried = _decode_cursor(
                cursor, kind="providers", order="asc", fingerprint=fingerprint, group_by=None
            )
            anchor = _anchor_key(raw_anchor)
    except _BadRequest as exc:
        return _refusal(signal, exc, read_at=read_at)

    root = Path(home)
    views: list[tuple[str, _ConfigView]] = []
    for name in scope:
        config_path = _profile_db(root, name).parent / "config.yaml"
        views.append((name, read_config_view(config_path, include_routes=include_routes)))
    config_revision = sum(view.revision for _, view in views)

    with _open_profiles(root, scope, conf, tmp_root, signal, read_at) as (handles, failures):
        seen_by_profile: dict[str, dict[str, _Seen]] = {}
        versions_by_profile: dict[str, dict[str, set[str]]] = {}
        for name, conn in handles.items():
            if _missing_columns(conn, "session_model_usage", _OBSERVED_COLUMNS):
                continue
            try:
                seen_by_profile[name] = _load_seen(conn)
                versions_by_profile[name] = _pricing_versions(conn)
            except sqlite3.Error:
                continue
        revision = config_revision + sum(_usage_revision(conn) for conn in handles.values())

        if cursor is not None:
            try:
                _check_revision(revision, carried, None)
            except _BadRequest as exc:
                return _refusal(signal, exc, read_at=read_at)

        rows: list[dict[str, Any]] = []
        for name, view in views:
            rows.extend(
                _view_rows(
                    name,
                    view,
                    seen=seen_by_profile.get(name, {}),
                    versions=versions_by_profile.get(name, {}),
                    redact=redact,
                    include_routes=include_routes,
                )
            )
        if provider is not None:
            rows = [row for row in rows if row.get("provider") == provider]
        rows.sort(key=_sort_key)
        page, has_more = _page(rows, anchor=anchor, limit=eff_limit)

        value: dict[str, Any] = {
            "filters": _redacted_filters(filters, redact),
            "providers": page,
            "pagination": {},
        }
        budget = _budget(conf)
        trimmed, has_more = _paginate_value(
            value,
            "providers",
            budget=budget,
            kind="providers",
            fingerprint=fingerprint,
            revision=revision,
            limit=eff_limit,
            limit_requested=limit,
            clamped=clamped,
            has_more=has_more,
        )
        # Codes only: a failure message can carry a filesystem path, and the §6.6 contract
        # never echoes one (§6.6.2 rule 2 / owner binding constraint on raw paths).
        reason = "; ".join(f"{item.profile}: {item.code}" for item in failures)
        if trimmed:
            # A budget cut outranks an exclusion note: the client must not treat this page
            # as complete, so the truncation code has to survive.
            note = f"response trimmed to {budget} bytes"
            if failures:
                note = f"{note}; {reason}"
            return _ok_envelope(
                signal,
                value,
                read_at,
                source=str(root),
                code="E_AGENT_LIMIT_TRUNCATED",
                reason=note,
                excluded=len(failures),
            )
        if failures:
            return _ok_envelope(
                signal,
                value,
                read_at,
                source=str(root),
                reason=reason,
                excluded=len(failures),
            )
        if not page:
            return _ok_envelope(signal, value, read_at, source=str(root), state="empty")
        return _ok_envelope(signal, value, read_at, source=str(root))


# --- fleet_provider_limits ------------------------------------------------------------


def _configured_providers(view: _ConfigView) -> list[str]:
    names: list[str] = []
    if view.model_provider:
        names.append(view.model_provider)
    for entry in view.providers:
        names.append(entry.name)
    return names


def fleet_provider_limits(
    home: str | os.PathLike[str],
    *,
    cfg: SessionsCfg | None = None,
    redaction: Any = None,
    profile: str | None = None,
    profiles: Sequence[str] | None = None,
    provider: str | None = None,
    limit: int | None = None,
    cursor: str | None = None,
    read_at: int | None = None,
) -> dict[str, Any]:
    """One row per ``(profile, provider)`` with every limit field ``null`` (§6.6.7).

    Hermes persists no limits/quota/plan source, so this tool is a declared-unavailable stub:
    the envelope is ``state: unknown`` with ``E_LIMITS_NOT_OBSERVABLE`` and every field carries
    ``NA_LIMITS_NOT_PERSISTED`` / ``NA_PLAN_NOT_PERSISTED``. No external quota API is called
    and no number is ever inferred from a config entry.
    """
    signal = SIGNALS["limits"]
    conf = cfg or SessionsCfg()
    redact = _Redactor(_extra_patterns(redaction))
    carried: tuple[float | None, int] = (None, -1)
    anchor: tuple[str, str, str, str, str] | None = None

    try:
        scope = _scope_profiles(conf, profile, profiles)
        eff_limit, clamped = _positive_int(
            limit, param="limit", default=LIMITS_DEFAULT_LIMIT, maximum=LIMITS_MAX_LIMIT
        )
        if provider is not None and (not isinstance(provider, str) or not provider):
            raise _BadRequest("provider must be a non-empty string")
        filters = {"profiles": sorted(scope), "provider": provider}
        fingerprint = _fingerprint(filters)
        if cursor is not None:
            raw_anchor, carried = _decode_cursor(
                cursor, kind="limits", order="asc", fingerprint=fingerprint, group_by=None
            )
            anchor = _anchor_key(raw_anchor)
    except _BadRequest as exc:
        return _refusal(signal, exc, read_at=read_at)

    root = Path(home)
    rows: list[dict[str, Any]] = []
    revision = 0
    for name in scope:
        config_path = _profile_db(root, name).parent / "config.yaml"
        view = read_config_view(config_path, include_routes=False)
        revision += view.revision
        for provider_name in sorted(set(_configured_providers(view))):
            if provider is not None and provider_name != provider:
                continue
            row: dict[str, Any] = {
                "profile": name,
                "provider": _redact_text(provider_name, redact),
            }
            why: dict[str, str] = {}
            for field_name in LIMIT_FIELDS:
                row[field_name] = None
                why[field_name] = (
                    "NA_PLAN_NOT_PERSISTED"
                    if field_name in _PLAN_FIELDS
                    else "NA_LIMITS_NOT_PERSISTED"
                )
            if view.error is not None:
                why["config"] = "NA_CONFIG_UNREADABLE"
            row["why"] = why
            rows.append(row)

    rows.sort(key=_sort_key)
    if cursor is not None:
        # Same revision contract as fleet_providers: a config edit mid-pagination must
        # invalidate the cursor (E_CURSOR_INVALID), never silently shift the page.
        try:
            _check_revision(revision, carried, None)
        except _BadRequest as exc:
            return _refusal(signal, exc, read_at=read_at)
    page, has_more = _page(rows, anchor=anchor, limit=eff_limit)
    value: dict[str, Any] = {
        "filters": _redacted_filters(filters, redact),
        "limits": page,
        "pagination": {},
    }
    budget = _budget(conf)
    trimmed, _more = _paginate_value(
        value,
        "limits",
        budget=budget,
        kind="limits",
        fingerprint=fingerprint,
        revision=revision,
        limit=eff_limit,
        limit_requested=limit,
        clamped=clamped,
        has_more=has_more,
    )
    reason = (
        "no durable limits source exists: no limit/quota/budget table in any local"
        " state.db, and the rate-limit tracker, account-usage cache and plan allotment"
        " are process memory only (DESIGN §6.6.7)"
    )
    if trimmed:
        # The stub keeps E_LIMITS_NOT_OBSERVABLE (E_AGENT_LIMIT_TRUNCATED is registered for
        # state ok only, and the not-observable statement must not be lost); the budget cut
        # still surfaces in pagination.truncated/has_more/next_cursor and in this reason.
        reason = f"{reason}; response trimmed to {budget} bytes"
    return envelope(
        signal,
        value,
        state="unknown",
        source=str(root),
        reason=reason,
        code=LIMITS_NOT_OBSERVABLE_CODE,
        read_at=read_at,
    )
