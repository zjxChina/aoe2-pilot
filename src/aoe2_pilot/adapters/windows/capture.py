"""Read-only capture of exactly one explicitly named Windows client area.

This module is deliberately small and testable:

* :class:`WindowSpec` never guesses: exactly one handle or one exact title.
* :class:`WindowCapture` checks existence, visibility, minimised state,
  foreground match and a valid client area before and after the grab.
* Pixels are the client area, top-down BGRA. Image pixel ``(x, y)`` therefore
  means client-area pixel ``(x, y)``; no DPI scaling is applied or claimed.
* The optional ``pywin32`` import happens only inside the real backend methods,
  so importing this module (and the core) never needs Win32.

The real backend has not been validated against a live game window in this
phase; DPI virtualisation, exclusive fullscreen and renderer-specific frames are
explicitly unverified.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import math
import ntpath
from typing import Mapping, Protocol, runtime_checkable

MAX_CLIENT_PIXELS = 8192 * 4320
GA_ROOT = 2


def has_visible_color(pixels: bytes) -> bool:
    """True if any B, G or R byte is non-zero (ignore the X/alpha byte)."""
    return any(
        pixels[index]
        for offset in (0, 1, 2)
        for index in range(offset, len(pixels), 4)
    )


class CaptureError(RuntimeError):
    """A read-only window capture refused to proceed."""

    def __init__(self, reason: str, detail: str = "") -> None:
        self.reason = reason
        self.detail = detail
        super().__init__(f"{reason}: {detail}" if detail else reason)


@dataclass(frozen=True, slots=True)
class WindowSpec:
    """Exactly one of a window handle or an exact window title."""

    handle: int | None = None
    title: str | None = None

    def __post_init__(self) -> None:
        if self.handle is not None and self.title is not None:
            raise ValueError("WindowSpec takes a handle or a title, not both.")
        if self.handle is None and self.title is None:
            raise ValueError("WindowSpec needs a handle or an exact title.")
        if self.handle is not None and (type(self.handle) is not int or self.handle <= 0):
            raise ValueError("window handle must be a positive integer.")
        if self.title is not None and (not isinstance(self.title, str) or not self.title):
            raise ValueError("window title must be an exact non-empty string.")

    def matches(self, window: "WindowInfo") -> bool:
        if self.handle is not None:
            return window.handle == self.handle
        return window.title == self.title

    def describe(self) -> str:
        if self.handle is not None:
            return f"handle={self.handle}"
        return f"title={self.title!r}"


@dataclass(frozen=True, slots=True)
class WindowInfo:
    """One top-level window as seen by the capture backend."""

    handle: int
    title: str
    visible: bool
    minimized: bool
    foreground: bool
    client_origin: tuple[int, int]
    client_size: tuple[int, int]
    process: str = ""
    process_id: int = 0

    def __post_init__(self) -> None:
        if type(self.handle) is not int or self.handle <= 0:
            raise ValueError("window handle must be a positive integer.")
        if not isinstance(self.title, str):
            raise ValueError("window title must be a string.")
        if type(self.process_id) is not int or self.process_id < 0:
            raise ValueError("process_id must be a non-negative integer.")
        for label in ("visible", "minimized", "foreground"):
            if not isinstance(getattr(self, label), bool):
                raise ValueError(f"{label} must be a bool.")
        origin = tuple(self.client_origin)
        size = tuple(self.client_size)
        if len(origin) != 2 or any(type(value) is not int for value in origin):
            raise ValueError("client_origin must be two integers.")
        if len(size) != 2 or any(type(value) is not int for value in size):
            raise ValueError("client_size must be two integers.")
        self._check_size(size)
        object.__setattr__(self, "client_origin", origin)
        object.__setattr__(self, "client_size", size)

    @staticmethod
    def _check_size(size: tuple[int, int]) -> None:
        width, height = size
        if width < 0 or height < 0:
            raise ValueError("client_size must not be negative.")
        if width * height > MAX_CLIENT_PIXELS:
            raise ValueError("client_size is unreasonably large.")


@dataclass(frozen=True, slots=True)
class CapturedWindow:
    """One accepted read-only grab of a client area."""

    window: WindowInfo
    size: tuple[int, int]
    pixels_bgra: bytes
    captured_at: float
    capture_seconds: float
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        width, height = self.size
        if width <= 0 or height <= 0:
            raise ValueError("captured size must be positive.")
        if len(self.pixels_bgra) != width * height * 4:
            raise ValueError("captured pixel buffer does not match its size.")
        for value in (self.captured_at, self.capture_seconds):
            if type(value) not in (int, float) or isinstance(value, bool):
                raise ValueError("capture timings must be numbers.")
            if not math.isfinite(float(value)) or value < 0:
                raise ValueError("capture timings must be finite and non-negative.")
        if not isinstance(self.metadata, Mapping):
            raise ValueError("capture metadata must be a mapping.")
        object.__setattr__(self, "metadata", dict(self.metadata))


@runtime_checkable
class ClientCaptureSession(Protocol):
    """One opened client DC; ``close`` must release every OS resource."""

    def read_bgra(self) -> bytes:
        """Return top-down BGRA bytes for the whole client area."""

    def close(self) -> None:
        """Release the DC/bitmap resources. Idempotent."""


@runtime_checkable
class WindowBackend(Protocol):
    """The narrow Win32 surface the capture service needs."""

    def list_windows(self, spec: WindowSpec) -> tuple[WindowInfo, ...]:
        """Read client geometry for the requested top-level window or title."""

    def open_client_dc(self, handle: int) -> ClientCaptureSession:
        """Open a read-only client-area DC session for one window handle."""


class WindowCapture:
    """Resolve, validate and grab exactly the requested client area."""

    def __init__(
        self,
        backend: WindowBackend,
        clock,
        *,
        foreground_poll_seconds: float = 0.25,
    ) -> None:
        if (
            type(foreground_poll_seconds) not in (int, float)
            or isinstance(foreground_poll_seconds, bool)
            or foreground_poll_seconds <= 0
        ):
            raise ValueError("foreground_poll_seconds must be a positive number.")
        self.backend = backend
        self.clock = clock
        self.foreground_poll_seconds = float(foreground_poll_seconds)

    def resolve(self, spec: WindowSpec, *, foreground_timeout_seconds: float = 0.0) -> WindowInfo:
        timeout = max(0.0, float(foreground_timeout_seconds))
        deadline = self.clock.monotonic() + timeout
        while True:
            matches = [
                window for window in self.backend.list_windows(spec) if spec.matches(window)
            ]
            if not matches:
                raise CaptureError(
                    "window_not_found", f"no window matches {spec.describe()}"
                )
            if len(matches) > 1:
                raise CaptureError(
                    "window_ambiguous",
                    f"{len(matches)} windows match {spec.describe()}; pass a handle",
                )
            window = matches[0]
            self._validate(window)
            if window.foreground:
                return window
            remaining = deadline - self.clock.monotonic()
            if remaining <= 0:
                raise CaptureError(
                    "window_not_foreground",
                    f"window {window.handle} is not the foreground window "
                    f"(waited {timeout:.1f}s)",
                )
            self.clock.sleep(min(self.foreground_poll_seconds, remaining))

    @staticmethod
    def _validate(window: WindowInfo) -> None:
        if not window.visible:
            raise CaptureError(
                "window_not_visible", f"window {window.handle} is not visible"
            )
        if window.minimized:
            raise CaptureError(
                "window_minimized", f"window {window.handle} is minimized"
            )
        width, height = window.client_size
        if width <= 0 or height <= 0:
            raise CaptureError(
                "client_area_invalid",
                f"window {window.handle} has an empty client area {width}x{height}",
            )

    def capture(
        self,
        spec: WindowSpec,
        *,
        foreground_timeout_seconds: float = 0.0,
    ) -> CapturedWindow:
        started = self.clock.monotonic()
        before = self.resolve(
            spec, foreground_timeout_seconds=foreground_timeout_seconds
        )
        session = None
        try:
            try:
                session = self.backend.open_client_dc(before.handle)
            except CaptureError:
                raise
            except Exception as error:
                raise CaptureError(
                    "capture_failed", f"{type(error).__name__}: {error}"
                ) from error
            try:
                pixels = session.read_bgra()
                captured_at = self.clock.monotonic()
            except CaptureError:
                raise
            except Exception as error:
                raise CaptureError(
                    "capture_failed", f"{type(error).__name__}: {error}"
                ) from error
        finally:
            if session is not None:
                try:
                    session.close()
                except Exception:
                    pass

        width, height = before.client_size
        if len(pixels) != width * height * 4:
            raise CaptureError(
                "capture_size_mismatch",
                f"expected {width * height * 4} bytes, got {len(pixels)}",
            )
        # BGRX: a black capture can still carry non-zero alpha/X, so only the
        # colour channels count as visible content.
        if not has_visible_color(pixels):
            raise CaptureError(
                "capture_blank", "captured client area has no visible colour"
            )

        after = self.resolve(WindowSpec(handle=before.handle))
        if (
            after.process_id != before.process_id
            or after.client_origin != before.client_origin
            or after.client_size != before.client_size
            or after.title != before.title
        ):
            raise CaptureError(
                "window_changed",
                "window process, title, position or client size changed during capture",
            )
        return CapturedWindow(
            window=after,
            size=before.client_size,
            pixels_bgra=bytes(pixels),
            captured_at=captured_at,
            capture_seconds=self.clock.monotonic() - started,
            metadata={"capture_method": "gdi_client_dc"},
        )


def _process_basename(process_id: int) -> str:
    if not process_id:
        return ""
    try:
        import ctypes
        from ctypes import wintypes
        import win32api
        import win32con

        query_image = ctypes.windll.kernel32.QueryFullProcessImageNameW
        query_image.argtypes = (
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.LPWSTR,
            ctypes.POINTER(wintypes.DWORD),
        )
        query_image.restype = wintypes.BOOL
        path = ctypes.create_unicode_buffer(32768)
        length = wintypes.DWORD(len(path))
        handle = win32api.OpenProcess(
            win32con.PROCESS_QUERY_LIMITED_INFORMATION, False, process_id
        )
        try:
            if not query_image(int(handle), 0, path, ctypes.byref(length)):
                return ""
        finally:
            win32api.CloseHandle(handle)
    except Exception:
        return ""
    return ntpath.basename(path.value).lower()


class _Win32ClientSession:
    """Real client-DC session. All Win32 resources are released in ``close``."""

    def __init__(self, handle: int) -> None:
        import win32con  # noqa: F401  (import checked here, not at module import)
        import win32gui
        import win32ui

        self._gui = win32gui
        self._handle = handle
        self._hdc = None
        self._source = None
        self._target = None
        self._bitmap = None
        self._previous = None
        self._pixels = None
        self._closed = False
        try:
            self._hdc = win32gui.GetDC(handle)
            if not self._hdc:
                raise RuntimeError("GetDC returned no DC")
            left, top, right, bottom = win32gui.GetClientRect(handle)
            width, height = right - left, bottom - top
            if width <= 0 or height <= 0:
                raise RuntimeError("client area is empty")
            self._source = win32ui.CreateDCFromHandle(self._hdc)
            self._target = self._source.CreateCompatibleDC()
            self._bitmap = win32ui.CreateBitmap()
            self._bitmap.CreateCompatibleBitmap(self._source, width, height)
            self._previous = self._target.SelectObject(self._bitmap)
            self._target.BitBlt(
                (0, 0), (width, height), self._source, (0, 0), win32con.SRCCOPY
            )
            self._pixels = bytes(self._bitmap.GetBitmapBits(True))
        except Exception:
            self.close()
            raise

    def read_bgra(self) -> bytes:
        if self._closed or self._pixels is None:
            raise RuntimeError("capture session is closed")
        return self._pixels

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            if self._target is not None and self._previous is not None:
                self._target.SelectObject(self._previous)
        except Exception:
            pass
        try:
            if self._target is not None:
                self._target.DeleteDC()
        except Exception:
            pass
        try:
            if self._bitmap is not None and self._gui is not None:
                self._gui.DeleteObject(self._bitmap.GetHandle())
        except Exception:
            pass
        try:
            if self._hdc is not None and self._gui is not None:
                self._gui.ReleaseDC(self._handle, self._hdc)
        except Exception:
            pass


class Win32CaptureBackend:
    """Real backend; imports ``pywin32`` lazily inside each call."""

    def list_windows(self, spec: WindowSpec | None = None) -> tuple[WindowInfo, ...]:
        import win32gui
        import win32process

        requested_handle = spec.handle if spec else None
        requested_title = spec.title if spec else None
        handles = []
        if requested_handle is not None:
            handles.append(requested_handle)
        else:
            def visit(handle, _extra):
                handles.append(handle)
                return True

            win32gui.EnumWindows(visit, None)

        foreground = win32gui.GetForegroundWindow()
        rows: list[WindowInfo] = []
        for handle in handles:
            try:
                if requested_handle is not None and (
                    not win32gui.IsWindow(handle)
                    or win32gui.GetAncestor(handle, GA_ROOT) != handle
                ):
                    continue
                title = win32gui.GetWindowText(handle)
                if not title or (requested_title is not None and title != requested_title):
                    continue
                left, top, right, bottom = win32gui.GetClientRect(handle)
                origin = win32gui.ClientToScreen(handle, (0, 0))
                visible = bool(win32gui.IsWindowVisible(handle))
                minimized = bool(win32gui.IsIconic(handle))
            except Exception:
                continue
            size = (int(right - left), int(bottom - top))
            if any(dimension < 0 for dimension in size):
                continue
            try:
                _, process_id = win32process.GetWindowThreadProcessId(handle)
            except Exception:
                process_id = 0
            rows.append(
                WindowInfo(
                    handle=handle,
                    title=title,
                    visible=visible,
                    minimized=minimized,
                    foreground=handle == foreground,
                    client_origin=(int(origin[0]), int(origin[1])),
                    client_size=size,
                    process=_process_basename(process_id),
                    process_id=int(process_id or 0),
                )
            )
        return tuple(rows)

    def open_client_dc(self, handle: int) -> ClientCaptureSession:
        return _Win32ClientSession(handle)
