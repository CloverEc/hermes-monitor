"""Stall, liveness and guard rules (DESIGN §4.1, §5.4, §5.7, §5.8) — M1/M2 stubs."""

from __future__ import annotations

from typing import Any

__all__ = ["evaluate_rules"]


def evaluate_rules(snapshot: dict[str, Any]) -> list[dict[str, Any]]:
    """Apply every enabled rule to a node snapshot and return fired findings."""
    raise NotImplementedError("M1")
