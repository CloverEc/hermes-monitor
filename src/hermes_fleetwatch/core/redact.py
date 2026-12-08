"""Secret scrubbing applied to every emitted string (DESIGN §7 invariant 2) — M1."""

from __future__ import annotations

__all__ = ["redact_text"]


def redact_text(text: str) -> str:
    """Replace token-like substrings with a fixed marker (regex parity with ctx.redact_text)."""
    raise NotImplementedError("M1")
