"""Secret scrubbing applied to emitted strings (DESIGN §7 invariant 2).

Patterns are deliberately narrow: whole PEM private-key blocks, known credential shapes
(OpenAI-style ``sk-``, GitHub ``ghp_``/``gho_``, Slack ``xox?-``, AWS ``AKIA``, bare
JWTs), ``Bearer`` and ``Basic`` Authorization headers, credentials embedded in URLs
(``scheme://user:pass@host``), and ``password``/``secret``/``token``/``api_key``
key-value pairs (shell, ``k=v`` and JSON forms). A match is replaced by the fixed marker
``REDACTED``; quoting is preserved so redacted JSON stays valid. Normal prose is left
untouched.

PEM blocks are the one multi-line rule and are handled first: everything from a
``-----BEGIN … PRIVATE KEY-----`` line through the matching ``-----END … PRIVATE KEY-----``
line becomes ``[REDACTED:PEM]``. An unterminated block (a BEGIN with no END, as happens
when evidence is itself truncated) is masked to the end of the string: missing an END
must not let key material survive.
"""

from __future__ import annotations

import re
from typing import Any, Final

__all__ = ["PEM_REDACTED", "REDACTED", "redact_obj", "redact_text"]

REDACTED: Final = "REDACTED"
#: Fixed marker for a masked PEM private-key block. It deliberately contains no
#: ``-----BEGIN``-shaped text, so a second redaction pass cannot re-match it.
PEM_REDACTED: Final = "[REDACTED:PEM]"

#: A complete PEM private-key block: any ``PRIVATE KEY`` label (RSA/EC/DSA/ENCRYPTED/
#: OPENSSH/plain), case-insensitive, non-greedy across newlines. Applied before every
#: single-token rule so key material is gone before any slicing can expose a fragment.
_PEM_BLOCK_RE: Final = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
    re.IGNORECASE | re.DOTALL,
)

#: Fail-closed companion: a BEGIN with no END (truncated evidence) masks to end of string.
_PEM_UNTERMINATED_RE: Final = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*\Z", re.IGNORECASE | re.DOTALL
)

#: Bare credential shapes. The match is replaced wholesale.
_TOKEN_PATTERNS: Final[tuple[re.Pattern[str], ...]] = (
    re.compile(r"\bsk-[A-Za-z0-9][A-Za-z0-9_-]{15,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    # A bare JWT: three base64url segments, the first always decodes to {"..." .
    re.compile(r"\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b"),
)

#: ``Authorization: Bearer <token>`` / ``Basic <base64>`` — keep the scheme, drop the
#: credential. Basic carries ``user:pass`` in base64, which is reversible by anyone.
_AUTH_SCHEME_RE: Final = re.compile(r"(?i)\b(bearer)\s+([A-Za-z0-9._~+/=-]{8,})")

#: ``Basic`` needs one extra guard: the scheme word is ordinary English, so a plain word
#: after it ("basic authentication") must not be scrubbed. A base64 blob of a credential
#: always contains a digit, ``+``, ``/`` or ``=`` padding, a dictionary word does not.
_BASIC_AUTH_RE: Final = re.compile(
    r"(?i)\b(basic)\s+((?=[A-Za-z0-9._~+/=-]*[0-9+/=])[A-Za-z0-9._~+/=-]{8,})"
)

#: ``scheme://user:pass@host`` — credentials in a URL (git remotes, webhooks, DSNs).
#: The user part is kept: it is the identity, not the secret.
_URL_USERINFO_RE: Final = re.compile(
    r"(?i)\b(?P<scheme>[a-z][a-z0-9+.\-]*://)(?P<user>[^/\s:@]+):(?P<pass>[^/\s@]+)@"
)

#: ``password=hunter2`` / ``"token": "abc"`` / ``secret: abc``. The value group keeps
#: surrounding quotes so replacements in JSON remain syntactically valid.
_KV_RE: Final = re.compile(
    r"(?i)\b(?P<key>password|passwd|secret|token|api[_-]?key|access[_-]?token|"
    r"refresh[_-]?token|client[_-]?secret)\b(?P<quote>[\"']?)"
    r"(?P<sep>\s*[:=]\s*)"
    r"(?P<value>\"[^\"]*\"|'[^']*'|[^\s,;&\"'}]+)"
)


def redact_text(text: str) -> str:
    """Return ``text`` with credential-like substrings replaced by ``REDACTED``.

    PEM private-key blocks are masked wholesale to ``[REDACTED:PEM]`` first; an
    unterminated BEGIN masks through the end of the string. The marker contains no
    BEGIN token, so repeated calls are idempotent.
    """
    redacted = _PEM_BLOCK_RE.sub(PEM_REDACTED, text)
    redacted = _PEM_UNTERMINATED_RE.sub(PEM_REDACTED, redacted)
    for pattern in _TOKEN_PATTERNS:
        redacted = pattern.sub(REDACTED, redacted)
    redacted = _AUTH_SCHEME_RE.sub(lambda m: f"{m.group(1)} {REDACTED}", redacted)
    redacted = _BASIC_AUTH_RE.sub(lambda m: f"{m.group(1)} {REDACTED}", redacted)
    redacted = _URL_USERINFO_RE.sub(
        lambda m: f"{m.group('scheme')}{m.group('user')}:{REDACTED}@", redacted
    )

    def _kv(match: re.Match[str]) -> str:
        key = match.group("key")
        quote = match.group("quote")
        sep = match.group("sep")
        value = match.group("value")
        if len(value) >= 2 and value[0] in "\"'" and value[-1] == value[0]:
            return f"{key}{quote}{sep}{value[0]}{REDACTED}{value[0]}"
        return f"{key}{quote}{sep}{REDACTED}"

    return _KV_RE.sub(_kv, redacted)


def redact_obj(obj: Any) -> Any:
    """Recursively redact string values inside dicts, lists and tuples.

    Keys are never rewritten (they are schema, not user text); non-string scalars are
    returned unchanged.
    """
    if isinstance(obj, str):
        return redact_text(obj)
    if isinstance(obj, dict):
        return {key: redact_obj(value) for key, value in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [redact_obj(item) for item in obj]
    return obj
