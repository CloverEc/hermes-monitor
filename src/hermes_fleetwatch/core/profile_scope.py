"""Ingestion-time profile scoping for every FleetWatch read path (QA-001).

``sessions.allow_profiles`` is a default-deny allowlist: a profile that is not
named there must be *completely undetectable* through the MCP surface — not by
name, id, log line, goal, cron entry, gateway lock, statistic, count, aggregate
delta, error message or evidence path.  Masking at the response layer is not
enough: the collector itself must never open the directory, database or log
file of a profile outside the list, because "open it and then delete the field"
still leaks through timing, error codes and partial shapes.

:class:`ProfileGate` is the one object every collector takes.  It is built once
from the loaded :class:`~hermes_fleetwatch.core.config.Config` and threaded
through the profile, log, state, gateway, resource, kanban and ops-view
collectors.  Collectors default to ``ProfileGate.from_config(cfg)`` so a caller
that forgets to pass one still gets the safe behaviour, never the old
home-wide enumeration.

Two further rules live here because they are the other half of the same
contract:

``drop_line``
    A shared (root-level) log file can carry lines about any profile.  Any line
    that names a profile outside the allowlist — or whose ``profile=...`` /
    ``profiles/<name>/`` attribution parses to one — is dropped *before* it is
    classified, counted or sampled, so the line cannot influence an aggregate
    either.

``collapse_board_fields``
    Board rows name profiles in ``assignee``/``actor``/``author``/... columns.
    A value that names a hidden profile is emitted as ``null`` — exactly the
    value an unassigned row carries — with no restricted flag, placeholder or
    count, so the column cannot be used as an existence oracle.

The two predicates deliberately use **different** matching strengths.
:meth:`ProfileGate.names_profile` (board cells) matches a hidden name only
exactly, or through an anchored ``profile=...`` / ``profiles/<name>/`` shape:
a bare substring rule would null *allowed* identities too (hidden ``ops`` would
erase allowed ``ops-backup``), which is a false negative for a permitted
profile.  :meth:`ProfileGate.drop_line` keeps a conservative substring test —
over-dropping a shared log line is fail-closed (it only costs an allowed
profile one line), while over-*keeping* a hidden one would leak it.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

__all__ = [
    "BOARD_IDENTITY_FIELDS",
    "DEFAULT_PROFILE",
    "ProfileGate",
    "profile_reference",
]

#: The literal ``sessions.allow_profiles`` name that makes the *root* home — the
#: host-level ``state.db`` and ``cron/`` rows Hermes attributes to no profile — part of
#: the allowlist.  Root rows are profile-scoped data (they carry the default profile's
#: goals, cron jobs, session ids), so they are denied unless this name is listed; pure
#: host metrics (uptime, disk, gateway process liveness) are a separate scope and stay
#: visible.  See ``docs/config.md`` §"Profile scope".
DEFAULT_PROFILE: str = "default"

#: Board columns whose value may be a profile name.  Collapsed to ``null`` when the
#: named profile is outside the allowlist (same shape as "unassigned").
BOARD_IDENTITY_FIELDS: frozenset[str] = frozenset(
    {
        "assignee",
        "actor",
        "author",
        "claimed_by",
        "claimer",
        "created_by",
        "owner",
        "profile",  # task run trigger / board run rows
        "profile_name",
        "reviewer",
        "task_assignee",
        "trigger",
        "triggered_by",
        "updated_by",
        "worker",
    }
)

#: A profile name as Hermes spells it: no separators, no wildcards.
_NAME_CHARS = r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}"

#: ``profile=name``, ``profile: name``, ``"profile": "name"`` — the shapes a log line
#: or a structured payload uses to attribute a record to a profile.
_ATTRIBUTION_RE = re.compile(rf"profile[\"']?\s*[=:]\s*[\"']?({_NAME_CHARS})", re.IGNORECASE)
#: ``profiles/<name>/`` evidence paths embedded in text — with or without a trailing
#: separator, so a path that ends the string is scrubbed too.
_PATH_RE = re.compile(rf"profiles/({_NAME_CHARS})/")
#: The same segment when it is not followed by ``/`` — a path can end at the end of the
#: string, before ``/sub``, or against JSON/sentence punctuation (``"``, ``,``, ``.``,
#: whitespace).  ``(?<!\.)`` keeps a trailing sentence period out of the captured name, and
#: ``\.(?=[A-Za-z0-9])`` still lets a dotted name (``qa-profile-nx.sub``) stay intact.  A
#: name that merely *starts* with the denied one (``qa-profile-nxyz``) is never rewritten.
_PATH_END_RE = re.compile(rf"profiles/({_NAME_CHARS})(?<!\.)(?![A-Za-z0-9_-]|\.(?=[A-Za-z0-9]))")

#: Replacement for a denied profile's name inside an emitted path.  Not a legal profile
#: name (``<`` and ``>`` are outside ``_NAME_CHARS``), so it cannot collide with one.
REDACTED_PROFILE_SEGMENT = "<redacted>"

#: Characters that may appear inside a profile name when scanning free text.
_TOKEN_SPLIT_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _is_name(value: Any) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(_NAME_CHARS, value))


def _text_tokens(value: str) -> list[str]:
    """Split free text into candidate profile names, stripping surrounding punctuation."""
    tokens: list[str] = []
    for raw in _TOKEN_SPLIT_RE.split(value):
        token = raw.strip("._-")
        if token:
            tokens.append(token)
    return tokens


@dataclass(frozen=True)
class ProfileGate:
    """The set of profiles a read is allowed to touch, plus the derived helpers."""

    #: Profile names named by ``sessions.allow_profiles``.  Literals only — the config
    #: loader rejects wildcards, so this set is the whole of the scope.
    allowed: frozenset[str] = frozenset()

    @classmethod
    def from_config(cls, cfg: Any) -> ProfileGate:
        """Build the gate from a loaded Config (empty allowlist ⇒ deny everything)."""
        sessions = getattr(cfg, "sessions", None)
        names = getattr(sessions, "allow_profiles", ()) or ()
        return cls(frozenset(str(name) for name in names if isinstance(name, str) and name))

    def allows(self, profile: str | None) -> bool:
        """True only for an explicitly allowlisted profile name."""
        return profile is not None and profile in self.allowed

    def denied(self, discovered: Iterable[str | None]) -> frozenset[str]:
        """Names seen on disk that this gate must not touch."""
        return frozenset(
            name
            for name in discovered
            if isinstance(name, str) and name and name not in self.allowed
        )

    def denied_in(self, home: str | Path) -> frozenset[str]:
        """Profile directory names present under ``home`` that this gate must not touch."""
        profiles = Path(home).expanduser() / "profiles"
        try:
            entries = sorted(profiles.iterdir(), key=lambda item: item.name)
        except OSError:
            return frozenset()
        discovered = [
            entry.name
            for entry in entries
            if entry.is_dir() and not entry.name.endswith(".deleted")
        ]
        return self.denied(discovered)

    def hides(self, name: str, homes: Iterable[str | Path]) -> bool:
        """True when ``name`` is a profile present on disk that this gate denies.

        Profile names are compared case-insensitively: the kanban ``task_runs.profile``
        filter is itself ``lower(trim(...))``, so a caller who spells a denied name in
        another case must get the same answer as one who spells it exactly.  A name that
        is *not* on disk is not "hidden" — it is absent, and the ordinary no-match path
        handles it.
        """
        folded = name.strip().casefold()
        if not folded:
            return False
        for home in homes:
            if folded in {hidden.casefold() for hidden in self.denied_in(home)}:
                return True
        return False

    def drop_line(self, text: str, denied: Iterable[str]) -> bool:
        """True when a shared log line must be dropped at ingestion.

        Drops the line if it mentions a known non-allowlisted profile name, or if a
        ``profile=<name>`` / ``profiles/<name>/`` attribution parses to a name this
        gate does not allow.  An unparseable line is kept: attribution is decided on
        evidence, and dropping every unstructured line would silently empty the
        anomaly channel for allowed profiles too.
        """
        blocked = {name for name in denied if isinstance(name, str) and name}
        for name in blocked:
            if name in text:
                return True
        for match in _ATTRIBUTION_RE.finditer(text):
            if not self.allows(match.group(1)):
                return True
        for match in _PATH_RE.finditer(text):
            if not self.allows(match.group(1)):
                return True
        return False

    def names_profile(self, value: Any, denied: Iterable[str]) -> bool:
        """True when ``value`` *is* a hidden profile's name, or anchors one.

        Exact match plus the anchored ``profile=<name>`` / ``profiles/<name>/`` shapes
        only — never a bare substring.  A substring rule over-collapses an *allowed*
        identity: a hidden ``ops`` would null an allowed ``ops-backup`` cell, silently
        erasing a permitted profile's attribution.  :meth:`drop_line` deliberately keeps
        the conservative substring test; the asymmetry is documented in the module
        docstring.
        """
        if not isinstance(value, str) or not value:
            return False
        stripped = value.strip()
        if self.allows(stripped):
            return False
        blocked = {name for name in denied if isinstance(name, str) and name}
        # Names are compared case-insensitively, matching :meth:`hides` and the board's
        # own ``lower(trim(...))`` profile filter: a hidden ``ops`` must collapse whether
        # it is spelled ``ops``, ``OPS`` or ``Profile=OPS``.  An *allowed* name, by
        # contrast, survives in any case — hidden ``ops`` must not blank allowed
        # ``ops-backup`` / ``OPS-BACKUP``.
        allowed_folded = {name.casefold() for name in self.allowed}
        blocked_folded = {name.casefold() for name in blocked}
        if stripped.casefold() in blocked_folded:
            return True
        for match in _ATTRIBUTION_RE.finditer(stripped):
            if match.group(1).casefold() not in allowed_folded:
                return True
        for match in _PATH_RE.finditer(stripped):
            if match.group(1).casefold() not in allowed_folded:
                return True
        return False

    def mentions_denied(self, value: Any, denied: Iterable[str]) -> bool:
        """True when ``value`` carries a denied profile name as a bare substring (casefold).

        Only for opaque host identifiers that are not attribution columns — a heartbeat
        ``backend_id`` such as ``qa-qa-profile-nx``.  Attribution columns keep the
        anchored :meth:`names_profile` rule so an allowed ``ops-backup`` is never erased
        by a hidden ``ops``.
        """
        if not isinstance(value, str) or not value:
            return False
        folded = value.casefold()
        return any(isinstance(name, str) and name and name.casefold() in folded for name in denied)

    def names_only_denied(self, value: Any, denied: Iterable[str]) -> bool:
        """True when every profile name ``value`` mentions is denied, and one is named.

        Used for free text whose *subject* is the disclosure: a body that talks only
        about denied profiles is unattributable, so it cannot be emitted even as an
        excerpt.  A body that also names an allowed profile is **mixed** — it stays
        subject to the ordinary ``include_body`` permission and :func:`redact_text`.
        """
        if not isinstance(value, str) or not value:
            return False
        blocked = {name for name in denied if isinstance(name, str) and name}
        if not blocked:
            return False
        blocked_folded = {name.casefold() for name in blocked}
        allowed_folded = {name.casefold() for name in self.allowed}
        subjects = [
            token
            for token in _text_tokens(value)
            if token.casefold() in blocked_folded or token.casefold() in allowed_folded
        ]
        return bool(subjects) and all(self.names_profile(token, blocked) for token in subjects)

    def scrub_paths(self, value: Any, denied: Iterable[str]) -> Any:
        """Rewrite ``profiles/<denied>`` path segments to ``profiles/<redacted>``.

        Shape-preserving: only the name segment changes, so a path stays a path and a
        sentence stays a sentence.  An allowed or absent name is left verbatim; matching
        is casefold, like every other profile-name comparison in this module.
        """
        if not isinstance(value, str) or not value:
            return value
        blocked_folded = {name.casefold() for name in denied if isinstance(name, str) and name}
        if not blocked_folded:
            return value

        def _replace(match: re.Match[str]) -> str:
            if match.group(1).casefold() in blocked_folded:
                return "profiles/" + REDACTED_PROFILE_SEGMENT
            return match.group(0)

        return _PATH_END_RE.sub(_replace, value)

    def collapse_board_fields(self, payload: Any, denied: Iterable[str]) -> Any:
        """Return ``payload`` with hidden-profile board columns set to ``null``.

        Works recursively over dicts/lists so it applies identically to a snapshot
        board section, a task row, a comment row, an event payload and a run trigger.
        A value that names a hidden profile becomes ``None`` — indistinguishable from
        the unassigned value the same column already uses.
        """
        blocked = tuple(name for name in denied if isinstance(name, str) and name)
        if not blocked:
            return payload

        def walk(node: Any, key: str | None = None) -> Any:
            if isinstance(node, dict):
                out: dict[str, Any] = {}
                for name, value in node.items():
                    if name in BOARD_IDENTITY_FIELDS and self.names_profile(value, blocked):
                        out[name] = None
                    else:
                        out[name] = walk(value, name)
                return out
            if isinstance(node, (list, tuple)):
                return [walk(item, key) for item in node]
            if key in BOARD_IDENTITY_FIELDS and self.names_profile(node, blocked):
                return None
            return node

        return walk(payload)


def profile_reference(value: Any) -> str | None:
    """Extract the profile name a board/log value refers to, or ``None``.

    Used by tests and by the tool layer to decide whether a *filter* argument names a
    hidden profile without ever resolving it to a path.
    """
    if not _is_name(value):
        return None
    return value
