"""Explicit read-only WGC backend for windows whose GDI client copy is black.

``windows-capture`` is an optional dependency. This module never imports it at
module import time and never falls back to monitor capture. It still uses the
same exact window resolution/state checks as the GDI path; only the pixel source
and the frame-to-client cropping differ.

Geometry rule: the WGC frame must match the measured DWM extended frame bounds
exactly, and the measured client rectangle must lie fully inside those bounds.
Only then is the client rectangle cropped out. Margins are never guessed and
title-bar height is never assumed; when geometry cannot be confirmed the capture
is refused.
"""

from __future__ import annotations

from dataclasses import dataclass
import math
import threading
from typing import Protocol, runtime_checkable

from .capture import (
    CaptureError,
    CapturedWindow,
    WindowCapture,
    WindowInfo,
    WindowSpec,
    has_visible_color,
)

WGC_GEOMETRY = "dwm_extended_frame_bounds+client_rect"
DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4


class DpiContext:
    """Set one thread's DPI awareness context for the whole WGC capture.

    Coordinates from ``ClientToScreen``, ``GetClientRect`` and DWM must share one
    physical pixel space. The context is restored in ``__exit__`` even when the
    capture fails; a failed set or restore is a refused capture, not a warning.
    """

    def __init__(self, set_context, get_context, *, context: int):
        if not callable(set_context) or not callable(get_context):
            raise ValueError("DPI context functions must be callable.")
        if type(context) is not int:
            raise ValueError("DPI context must be an integer handle.")
        self._set = set_context
        self._get = get_context
        self._context = context
        self._previous = None
        self._entered = False

    def __enter__(self) -> "DpiContext":
        previous = self._get()
        if previous is None:
            raise CaptureError(
                "wgc_dpi_context_failed",
                "GetThreadDpiAwarenessContext returned null",
            )
        result = self._set(self._context)
        if not result:
            raise CaptureError(
                "wgc_dpi_context_failed",
                "SetThreadDpiAwarenessContext returned null",
            )
        self._previous = previous
        self._entered = True
        return self

    def __exit__(self, exc_type, exc, traceback) -> bool:
        if self._entered:
            self._entered = False
            restored = self._set(self._previous)
            if not restored:
                raise CaptureError(
                    "wgc_dpi_restore_failed",
                    "SetThreadDpiAwarenessContext could not restore the old context",
                )
        return False


def system_dpi_context() -> DpiContext:
    """The real Win32 thread DPI context; imports ctypes only when called."""
    try:
        import ctypes

        user32 = ctypes.windll.user32
        set_context = user32.SetThreadDpiAwarenessContext
        set_context.argtypes = (ctypes.c_ssize_t,)
        set_context.restype = ctypes.c_ssize_t
        get_context = user32.GetThreadDpiAwarenessContext
        get_context.restype = ctypes.c_ssize_t
    except (AttributeError, OSError) as error:
        raise CaptureError(
            "wgc_dpi_context_unavailable",
            f"SetThreadDpiAwarenessContext is unavailable: {type(error).__name__}: {error}",
        ) from error
    return DpiContext(
        set_context,
        get_context,
        context=DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2,
    )


@dataclass(frozen=True, slots=True)
class WgcFrame:
    """One raw WGC frame: BGRA pixels for the whole captured window."""

    width: int
    height: int
    pixels_bgra: bytes

    def __post_init__(self) -> None:
        if type(self.width) is not int or type(self.height) is not int:
            raise ValueError("WGC frame size must be integers.")
        if self.width <= 0 or self.height <= 0:
            raise ValueError("WGC frame size must be positive.")
        if len(self.pixels_bgra) != self.width * self.height * 4:
            raise ValueError(
                "WGC pixel buffer does not match the reported frame size."
            )


@dataclass(frozen=True, slots=True)
class WgcGeometry:
    """Measured screen-space bounds, in one process DPI context."""

    frame_bounds: tuple[int, int, int, int]
    client_bounds: tuple[int, int, int, int]

    def __post_init__(self) -> None:
        for label, rect in (
            ("frame_bounds", self.frame_bounds),
            ("client_bounds", self.client_bounds),
        ):
            if (
                not isinstance(rect, (tuple, list))
                or len(rect) != 4
                or any(type(value) is not int for value in rect)
            ):
                raise ValueError(f"{label} must be four integers (l, t, r, b).")
            left, top, right, bottom = rect
            if right <= left or bottom <= top:
                raise ValueError(f"{label} must describe a non-empty rectangle.")
        object.__setattr__(self, "frame_bounds", tuple(self.frame_bounds))
        object.__setattr__(self, "client_bounds", tuple(self.client_bounds))

    @property
    def frame_size(self) -> tuple[int, int]:
        left, top, right, bottom = self.frame_bounds
        return (right - left, bottom - top)

    @property
    def client_size(self) -> tuple[int, int]:
        left, top, right, bottom = self.client_bounds
        return (right - left, bottom - top)

    def crop_rect(self) -> tuple[int, int, int, int]:
        """Client bounds relative to the frame bounds: (l, t, r, b)."""
        frame_left, frame_top = self.frame_bounds[:2]
        left, top, right, bottom = self.client_bounds
        return (
            left - frame_left,
            top - frame_top,
            right - frame_left,
            bottom - frame_top,
        )


@runtime_checkable
class WgcGrabber(Protocol):
    def grab(self, handle: int, *, timeout_seconds: float) -> WgcFrame:
        """Return exactly one frame for this HWND, or raise CaptureError."""


@runtime_checkable
class WgcGeometryProvider(Protocol):
    def measure(self, handle: int) -> WgcGeometry:
        """Measure the physical frame/client bounds for this HWND."""


def crop_bgra(
    pixels: bytes,
    frame_size: tuple[int, int],
    crop: tuple[int, int, int, int],
) -> bytes:
    """Crop a top-down BGRA buffer to the given (l, t, r, b) rectangle."""
    frame_width, frame_height = frame_size
    left, top, right, bottom = crop
    if left < 0 or top < 0 or right > frame_width or bottom > frame_height:
        raise CaptureError(
            "wgc_geometry_mismatch",
            f"crop {crop} is outside the {frame_width}x{frame_height} frame",
        )
    if right <= left or bottom <= top:
        raise CaptureError("wgc_geometry_mismatch", f"crop {crop} is empty")
    rows = []
    for y in range(top, bottom):
        start = (y * frame_width + left) * 4
        end = (y * frame_width + right) * 4
        rows.append(pixels[start:end])
    return b"".join(rows)


class WgcCaptureService:
    """Resolve the window, grab one WGC frame, crop it to the client area."""

    def __init__(
        self,
        *,
        resolver: WindowCapture,
        grabber: WgcGrabber,
        geometry: WgcGeometryProvider,
        clock,
    ) -> None:
        self.resolver = resolver
        self.grabber = grabber
        self.geometry = geometry
        self.clock = clock

    def capture(
        self,
        spec: WindowSpec,
        *,
        foreground_timeout_seconds: float = 0.0,
        timeout_seconds: float = 5.0,
    ) -> CapturedWindow:
        if (
            type(timeout_seconds) not in (int, float)
            or isinstance(timeout_seconds, bool)
            or not math.isfinite(float(timeout_seconds))
            or timeout_seconds <= 0
        ):
            raise ValueError("WGC timeout_seconds must be finite and positive.")
        started = self.clock.monotonic()
        before = self.resolver.resolve(
            spec, foreground_timeout_seconds=foreground_timeout_seconds
        )
        geometry = self._measure_geometry(before)
        # Conservative capture time: earlier than the frame's arrival, so TTL
        # checks are never loosened by WGC callback latency.
        captured_at = self.clock.monotonic()
        frame = self.grabber.grab(before.handle, timeout_seconds=timeout_seconds)
        if (frame.width, frame.height) != geometry.frame_size:
            raise CaptureError(
                "wgc_geometry_mismatch",
                f"WGC frame {frame.width}x{frame.height} does not match measured "
                f"extended frame bounds {geometry.frame_size}",
            )
        if not has_visible_color(frame.pixels_bgra):
            raise CaptureError("capture_blank", "WGC frame has no visible colour")
        crop = geometry.crop_rect()
        client_width, client_height = geometry.client_size
        if crop == (0, 0, frame.width, frame.height):
            cropped = frame.pixels_bgra
            crop_applied = False
        else:
            cropped = crop_bgra(
                frame.pixels_bgra, (frame.width, frame.height), crop
            )
            crop_applied = True
        if not has_visible_color(cropped):
            raise CaptureError(
                "capture_blank", "cropped client area has no visible colour"
            )
        if len(cropped) != client_width * client_height * 4:
            raise CaptureError(
                "wgc_geometry_mismatch",
                "cropped client buffer does not match the measured client size",
            )

        self._check_unchanged(before, geometry)
        return CapturedWindow(
            window=before,
            size=(client_width, client_height),
            pixels_bgra=cropped,
            captured_at=captured_at,
            capture_seconds=self.clock.monotonic() - started,
            metadata={
                "capture_method": "wgc_window",
                "geometry": WGC_GEOMETRY,
                "frame_size": [frame.width, frame.height],
                "client_size": [client_width, client_height],
                "frame_bounds": list(geometry.frame_bounds),
                "client_bounds": list(geometry.client_bounds),
                "crop": list(crop),
                "crop_applied": crop_applied,
                "capture_started_at": captured_at,
                "dpi_note": (
                    "frame/client bounds were compared in one process DPI context; "
                    "DPI virtualisation is not verified"
                ),
            },
        )

    def _measure_geometry(self, window: WindowInfo) -> WgcGeometry:
        try:
            geometry = self.geometry.measure(window.handle)
        except CaptureError:
            raise
        except Exception as error:
            raise CaptureError(
                "wgc_geometry_unavailable",
                f"{type(error).__name__}: {error}",
            ) from error
        if geometry.client_size != window.client_size:
            raise CaptureError(
                "wgc_geometry_mismatch",
                f"measured client size {geometry.client_size} does not match "
                f"Win32 client size {window.client_size}; refusing a mixed-DPI crop",
            )
        if geometry.client_bounds[:2] != window.client_origin:
            raise CaptureError(
                "wgc_geometry_mismatch",
                f"measured client origin {geometry.client_bounds[:2]} does not "
                f"match Win32 client origin {window.client_origin}; refusing a "
                "mixed-DPI crop",
            )
        self._check_inside(geometry)
        return geometry

    @staticmethod
    def _check_inside(geometry: WgcGeometry) -> None:
        frame_left, frame_top, frame_right, frame_bottom = geometry.frame_bounds
        left, top, right, bottom = geometry.client_bounds
        if not (
            frame_left <= left
            and frame_top <= top
            and right <= frame_right
            and bottom <= frame_bottom
        ):
            raise CaptureError(
                "wgc_geometry_mismatch",
                "measured client rectangle is not fully inside the extended "
                "frame bounds",
            )

    def _check_unchanged(
        self, before: WindowInfo, geometry: WgcGeometry
    ) -> None:
        after = self.resolver.resolve(WindowSpec(handle=before.handle))
        after_geometry = self._measure_geometry(after)
        if (
            after.process_id != before.process_id
            or after.client_origin != before.client_origin
            or after.client_size != before.client_size
            or after.title != before.title
            or after_geometry.frame_bounds != geometry.frame_bounds
            or after_geometry.client_bounds != geometry.client_bounds
        ):
            raise CaptureError(
                "window_changed",
                "window process, title, position, client size or frame bounds changed "
                "during capture",
            )


class Win32WgcGeometry:
    """Real geometry provider: DWM extended frame bounds + client rect."""

    def measure(self, handle: int) -> WgcGeometry:
        try:
            import ctypes
            from ctypes import wintypes
            import win32gui
        except ImportError as error:
            raise CaptureError(
                "wgc_unavailable",
                f"pywin32 is required for WGC geometry: {error}",
            ) from error
        rect = wintypes.RECT()
        try:
            dwm = ctypes.windll.dwmapi.DwmGetWindowAttribute
            dwm.argtypes = (
                wintypes.HWND,
                wintypes.DWORD,
                ctypes.c_void_p,
                wintypes.DWORD,
            )
            dwm.restype = ctypes.c_long
            result = dwm(
                wintypes.HWND(handle),
                9,  # DWMWA_EXTENDED_FRAME_BOUNDS
                ctypes.byref(rect),
                ctypes.sizeof(rect),
            )
        except Exception as error:
            raise CaptureError(
                "wgc_geometry_unavailable",
                f"DwmGetWindowAttribute failed: {type(error).__name__}: {error}",
            ) from error
        if result != 0:
            raise CaptureError(
                "wgc_geometry_unavailable",
                f"DwmGetWindowAttribute returned HRESULT {result}",
            )
        try:
            left, top = win32gui.ClientToScreen(handle, (0, 0))
            client_width, client_height = win32gui.GetClientRect(handle)[2:]
        except Exception as error:
            raise CaptureError(
                "wgc_geometry_unavailable",
                f"client rect measurement failed: {type(error).__name__}: {error}",
            ) from error
        return WgcGeometry(
            frame_bounds=(int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)),
            client_bounds=(
                int(left),
                int(top),
                int(left) + int(client_width),
                int(top) + int(client_height),
            ),
        )


def _copy_frame(frame) -> tuple[bytes, int, int]:
    """Copy the callback BGRA buffer before the library invalidates it."""
    buffer = frame.frame_buffer
    pixels = buffer.tobytes() if hasattr(buffer, "tobytes") else bytes(buffer)
    shape = getattr(buffer, "shape", None)
    if shape is not None and len(shape) >= 2:
        height, width = int(shape[0]), int(shape[1])
    else:
        width = int(getattr(frame, "width", 0))
        height = int(getattr(frame, "height", 0))
    return pixels, width, height


def _load_windows_capture():
    from windows_capture import WindowsCapture

    return WindowsCapture


class WindowsCaptureGrabber:
    """One bounded WGC grab.

    The native ``start``/``stop``/``wait`` path may join internally, so the
    capture runs on a daemon thread and the caller waits only on an event with a
    deadline. The native stop is attempted in a short-lived helper thread; if the
    package ignores it, the daemon thread is abandoned. This is a documented
    limitation, not a bounded native guarantee.
    """

    def __init__(self, *, capture_factory=None, module_loader=None) -> None:
        self._capture_factory = capture_factory
        self._module_loader = module_loader

    def grab(self, handle: int, *, timeout_seconds: float) -> WgcFrame:
        factory = self._capture_factory
        if factory is None:
            loader = self._module_loader or _load_windows_capture
            try:
                factory = loader()
            except ImportError as error:
                raise CaptureError(
                    "wgc_unavailable",
                    "windows-capture is not installed; install the optional "
                    f"dependency (windows-capture==2.0.1): {error}",
                ) from error
        try:
            capture = factory(window_hwnd=handle, cursor_capture=False)
        except Exception as error:
            raise CaptureError(
                "wgc_native_error",
                f"WindowsCapture could not start: {type(error).__name__}: {error}",
            ) from error

        holder: dict[str, object] = {}
        done = threading.Event()

        def on_frame_arrived(frame, control):
            try:
                pixels, width, height = _copy_frame(frame)
                holder.update(pixels=pixels, width=width, height=height)
            except Exception as error:  # keep the native failure, do not hide it
                holder["error"] = error
            finally:
                holder["control"] = control
                # The 2.0.1 callback control only records a stop for this very
                # callback; stopping after it returns is too late. Stop here,
                # before waking the caller. A late first frame therefore still
                # stops itself even if the caller already timed out.
                try:
                    control.stop()
                    holder["stopped"] = True
                except Exception as error:
                    holder.setdefault("stop_error", error)
                done.set()

        def on_closed():
            done.set()

        try:
            _register(capture, "on_frame_arrived", on_frame_arrived)
            _register(capture, "on_closed", on_closed)
        except CaptureError:
            raise
        except Exception as error:
            raise CaptureError(
                "wgc_native_error",
                f"event registration failed: {type(error).__name__}: {error}",
            ) from error

        def run():
            try:
                capture.start()
            except Exception as error:
                holder.setdefault("error", error)
                done.set()

        thread = threading.Thread(
            target=run, name="gva-wgc-capture", daemon=True
        )
        thread.start()
        completed = done.wait(timeout_seconds)
        control = holder.get("control")
        if control is not None and not holder.get("stopped"):
            stopper = threading.Thread(
                target=_stop_quietly, args=(control,), daemon=True
            )
            stopper.start()
            stopper.join(timeout=0.5)
        if not completed:
            raise CaptureError(
                "wgc_timeout", f"no WGC frame within {timeout_seconds:g}s"
            )
        if isinstance(holder.get("error"), BaseException):
            error = holder["error"]
            raise CaptureError(
                "wgc_native_error", f"{type(error).__name__}: {error}"
            ) from error
        if "pixels" not in holder:
            raise CaptureError(
                "wgc_closed", "capture closed before a frame arrived"
            )
        try:
            return WgcFrame(
                width=int(holder["width"]),
                height=int(holder["height"]),
                pixels_bgra=holder["pixels"],
            )
        except (TypeError, ValueError) as error:
            raise CaptureError(
                "wgc_native_error", f"invalid callback frame: {error}"
            ) from error


def _register(capture, name: str, handler) -> None:
    """Register one callback; supports the decorator and attribute APIs."""
    event = getattr(capture, "event", None)
    if event is not None:
        try:
            event(handler)
            return
        except TypeError:
            pass
    if hasattr(capture, name):
        setattr(capture, name, handler)
        return
    raise CaptureError(
        "wgc_native_error", f"capture does not expose a callback slot {name!r}"
    )


def _stop_quietly(control) -> None:
    try:
        control.stop()
    except Exception:
        pass
