"""Clocks used to timestamp frames, decisions and verification waits."""

from __future__ import annotations

from dataclasses import dataclass, field
import math
import time
from typing import Protocol, runtime_checkable


@runtime_checkable
class Clock(Protocol):
    """A monotonic time source plus an explicit, bounded wait."""

    def monotonic(self) -> float:
        """Return seconds from an arbitrary but monotonic origin."""

    def sleep(self, seconds: float) -> None:
        """Advance time by ``seconds``."""


@dataclass
class ManualClock:
    """Deterministic clock advanced by the caller or by :meth:`sleep`."""

    now: float = 0.0
    sleeps: list[float] = field(default_factory=list)

    def __post_init__(self) -> None:
        if type(self.now) not in (int, float) or not math.isfinite(float(self.now)):
            raise ValueError(f"ManualClock needs a finite start time, got {self.now!r}.")
        self.now = float(self.now)

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        if type(seconds) not in (int, float) or isinstance(seconds, bool):
            raise ValueError(f"sleep needs a number of seconds, got {seconds!r}.")
        value = float(seconds)
        if not math.isfinite(value) or value < 0:
            raise ValueError(f"sleep needs finite, non-negative seconds, got {seconds!r}.")
        self.sleeps.append(value)
        self.now += value

    def advance(self, seconds: float) -> None:
        """Move forward without recording a sleep."""
        if type(seconds) not in (int, float) or isinstance(seconds, bool):
            raise ValueError(f"advance needs a number of seconds, got {seconds!r}.")
        value = float(seconds)
        if not math.isfinite(value) or value < 0:
            raise ValueError(f"advance needs finite, non-negative seconds, got {seconds!r}.")
        self.now += value

    def set(self, now: float) -> None:
        """Jump to a later time; a monotonic clock cannot move backwards."""
        if type(now) not in (int, float) or isinstance(now, bool) or not math.isfinite(float(now)):
            raise ValueError(f"set needs a finite time, got {now!r}.")
        value = float(now)
        if value < self.now:
            raise ValueError("ManualClock cannot move backwards.")
        self.now = value


class SystemClock:
    """The real monotonic clock; use only outside deterministic tests."""

    def monotonic(self) -> float:
        return time.monotonic()

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)
