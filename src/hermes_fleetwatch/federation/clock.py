"""Injectable clock abstraction for deterministic federation tests."""

from __future__ import annotations

import time
from typing import Protocol


class Clock(Protocol):
    def now(self) -> float: ...


class SystemClock:
    """Wall-clock implementation; the only clock used outside tests."""

    def now(self) -> float:
        return time.time()


class FakeClock:
    """Manually advanced clock for rate-limit, TTL and state-machine tests."""

    def __init__(self, start: float = 1_800_000_000.0) -> None:
        self._now = float(start)

    def now(self) -> float:
        return self._now

    def now_int(self) -> int:
        return int(self._now)

    def advance(self, seconds: float) -> float:
        self._now += float(seconds)
        return self._now

    def set(self, value: float) -> None:
        if value < self._now:
            raise ValueError("FakeClock cannot move backwards")
        self._now = float(value)
