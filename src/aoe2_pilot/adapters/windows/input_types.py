"""Window identity and receipt types for guarded input."""

from dataclasses import dataclass, field
import math
from typing import Mapping


AOE2_PROCESS_NAMES = ("aoe2de_s.exe", "aoe2de.exe")


@dataclass(frozen=True, slots=True)
class ClickRequest:
    """Everything the input backend must re-verify before one left click."""

    handle: int
    process_id: int
    process: str
    client_origin: tuple[int, int]
    client_size: tuple[int, int]
    image_point: tuple[int, int]
    expires_at: float = 0.0
    expected_process_names: tuple[str, ...] = AOE2_PROCESS_NAMES

    def __post_init__(self) -> None:
        if type(self.handle) is not int or self.handle <= 0:
            raise ValueError("handle must be a positive integer.")
        if type(self.process_id) is not int or self.process_id <= 0:
            raise ValueError("process_id must be a positive integer.")
        if not isinstance(self.process, str) or not self.process:
            raise ValueError("process basename must be a non-empty string.")
        if (
            type(self.expires_at) not in (int, float)
            or isinstance(self.expires_at, bool)
            or not math.isfinite(float(self.expires_at))
            or self.expires_at < 0
        ):
            raise ValueError("expires_at must be finite and non-negative.")
        for label, pair in (
            ("client_origin", self.client_origin),
            ("client_size", self.client_size),
            ("image_point", self.image_point),
        ):
            if (
                not isinstance(pair, (tuple, list))
                or len(pair) != 2
                or any(type(value) is not int for value in pair)
            ):
                raise ValueError(f"{label} must be two integers.")
        width, height = self.client_size
        x, y = self.image_point
        if not (0 <= x < width and 0 <= y < height):
            raise ValueError("image_point must lie inside the captured client area.")

    @property
    def screen_point(self) -> tuple[int, int]:
        return (self.client_origin[0] + self.image_point[0],
                self.client_origin[1] + self.image_point[1])


@dataclass(frozen=True, slots=True)
class ClickReceipt:
    """The input backend's receipt. ``uncertain`` means input may have happened."""

    status: str
    code: str = ""
    detail: str = ""
    sent_count: int = 0
    down_sent: bool = False
    up_sent: bool = False
    checks: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        status = self.status.strip().lower() if isinstance(self.status, str) else ""
        if status not in {"sent", "rejected", "uncertain"}:
            raise ValueError(f"unknown click receipt status {self.status!r}.")
        object.__setattr__(self, "status", status)
        if not isinstance(self.checks, Mapping):
            raise ValueError("click checks must be a mapping.")
        object.__setattr__(self, "checks", dict(self.checks))

    @property
    def executed(self) -> bool:
        return self.status in {"sent", "uncertain"}
