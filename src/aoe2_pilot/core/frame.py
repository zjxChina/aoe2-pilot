"""Frames: identified, timestamped images and the window they came from.

A frame always carries a unique id, a monotonic capture time, the image size and
an opaque reference to the original image. A live frame also carries the window
identity and the image-to-window coordinate mapping. A replay/offline image has
no window at all: ``window`` and ``coordinate_mapping`` are ``None`` and
``is_replay`` is true, so "no real window" is explicit instead of a fake handle.
"""

from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Any


def _as_size(size: object, label: str = "size") -> tuple[int, int]:
    if not isinstance(size, (tuple, list)) or len(size) != 2:
        raise ValueError(f"{label} must be a (width, height) pair, got {size!r}.")
    width, height = size
    if type(width) is not int or type(height) is not int or width <= 0 or height <= 0:
        raise ValueError(f"{label} must be two positive integers, got {size!r}.")
    return (width, height)


def _as_seconds(value: object, label: str) -> float:
    if type(value) not in (int, float) or isinstance(value, bool):
        raise ValueError(f"{label} must be a number of seconds, got {value!r}.")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{label} must be finite, got {value!r}.")
    return number


def _as_point(value: object, label: str = "point") -> tuple[float, float]:
    if not isinstance(value, (tuple, list)) or len(value) != 2:
        raise ValueError(f"{label} must be an (x, y) pair, got {value!r}.")
    x, y = value
    if type(x) not in (int, float) or type(y) not in (int, float):
        raise ValueError(f"{label} must be numeric, got {value!r}.")
    if type(x) is bool or type(y) is bool:
        raise ValueError(f"{label} must be numeric, got {value!r}.")
    if not math.isfinite(float(x)) or not math.isfinite(float(y)):
        raise ValueError(f"{label} must be finite, got {value!r}.")
    return (float(x), float(y))


@dataclass(frozen=True, slots=True)
class CoordinateMapping:
    """Affine map between image pixels and a window client coordinate space."""

    image_size: tuple[int, int]
    origin: tuple[float, float] = (0.0, 0.0)
    scale: tuple[float, float] = (1.0, 1.0)

    def __post_init__(self) -> None:
        size = _as_size(self.image_size, "image_size")
        origin = _as_point(self.origin, "origin")
        scale = _as_point(self.scale, "scale")
        if scale[0] <= 0 or scale[1] <= 0:
            raise ValueError(f"scale must be positive, got {self.scale!r}.")
        object.__setattr__(self, "image_size", size)
        object.__setattr__(self, "origin", origin)
        object.__setattr__(self, "scale", scale)

    def to_window(self, point: tuple[int, int] | list[int]) -> tuple[int, int]:
        """Map an in-image pixel to a window client coordinate."""
        x, y = _as_point(point)
        if not (0 <= x < self.image_size[0] and 0 <= y < self.image_size[1]):
            raise ValueError(f"Image point {point!r} is outside {self.image_size}.")
        return (
            round(x * self.scale[0] + self.origin[0]),
            round(y * self.scale[1] + self.origin[1]),
        )

    def to_image(self, point: tuple[int, int] | list[int]) -> tuple[float, float]:
        """Map a window client coordinate back to image pixels."""
        x, y = _as_point(point)
        return (
            (x - self.origin[0]) / self.scale[0],
            (y - self.origin[1]) / self.scale[1],
        )


@dataclass(frozen=True, slots=True)
class WindowIdentity:
    """Opaque identity of the OS window a live frame was captured from."""

    handle: int
    title: str = ""
    process: str = ""

    def __post_init__(self) -> None:
        if type(self.handle) is not int or self.handle <= 0:
            raise ValueError(f"window handle must be a positive integer, got {self.handle!r}.")
        if not isinstance(self.title, str) or not isinstance(self.process, str):
            raise ValueError("window title and process must be strings.")


@dataclass(frozen=True, slots=True)
class Frame:
    """One captured image plus the identity needed to act on it."""

    frame_id: str
    captured_at: float
    size: tuple[int, int]
    image: Any | None = None
    window: WindowIdentity | None = None
    coordinate_mapping: CoordinateMapping | None = None
    source: str = "unknown"

    def __post_init__(self) -> None:
        if not isinstance(self.frame_id, str) or not self.frame_id.strip():
            raise ValueError("frame_id must be a non-empty string.")
        captured_at = _as_seconds(self.captured_at, "captured_at")
        if captured_at < 0:
            raise ValueError("captured_at must not be negative.")
        size = _as_size(self.size)
        if not isinstance(self.source, str) or not self.source.strip():
            raise ValueError("source must be a non-empty string.")
        if self.window is None:
            if self.coordinate_mapping is not None:
                raise ValueError(
                    "A frame without a window must not claim a window coordinate "
                    "mapping; build replay frames with Frame.replay()."
                )
        else:
            if not isinstance(self.window, WindowIdentity):
                raise ValueError("window must be a WindowIdentity or None.")
            if self.coordinate_mapping is None:
                raise ValueError(
                    "A frame with a window must include the image-to-window "
                    "coordinate mapping."
                )
            if not isinstance(self.coordinate_mapping, CoordinateMapping):
                raise ValueError("coordinate_mapping must be a CoordinateMapping.")
            if self.coordinate_mapping.image_size != size:
                raise ValueError(
                    "coordinate_mapping.image_size must match the frame size."
                )
        object.__setattr__(self, "captured_at", captured_at)
        object.__setattr__(self, "size", size)

    @property
    def is_replay(self) -> bool:
        """True when the frame came from an image, not a live window."""
        return self.window is None

    def age(self, now: float) -> float:
        """Seconds between capture and ``now``, from one monotonic clock."""
        moment = _as_seconds(now, "now")
        age = moment - self.captured_at
        if age < 0:
            raise ValueError(
                "now precedes captured_at; capture times must come from the same "
                "monotonic clock."
            )
        return age

    @classmethod
    def replay(
        cls,
        frame_id: str,
        captured_at: float,
        size: tuple[int, int],
        *,
        image: Any | None = None,
        source: str = "replay",
    ) -> "Frame":
        """Build a frame for a recorded or offline image: explicitly no window."""
        return cls(
            frame_id=frame_id,
            captured_at=captured_at,
            size=size,
            image=image,
            window=None,
            coordinate_mapping=None,
            source=source,
        )

    @classmethod
    def live(
        cls,
        frame_id: str,
        captured_at: float,
        size: tuple[int, int],
        window: WindowIdentity,
        *,
        mapping: CoordinateMapping | None = None,
        image: Any | None = None,
        source: str = "live",
    ) -> "Frame":
        """Build a frame captured from a real window; mapping defaults to identity."""
        if mapping is None:
            mapping = CoordinateMapping(size)
        return cls(
            frame_id=frame_id,
            captured_at=captured_at,
            size=size,
            image=image,
            window=window,
            coordinate_mapping=mapping,
            source=source,
        )
