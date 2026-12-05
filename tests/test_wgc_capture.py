"""Explicit WGC backend: geometry confirmation, cropping, bounded grab failures."""

from dataclasses import replace
import threading
import time
import unittest

from aoe2_pilot.adapters.windows.capture import (
    CaptureError,
    WindowInfo,
    WindowSpec,
)
from aoe2_pilot.adapters.windows.wgc import (
    DpiContext,
    WgcCaptureService,
    WgcFrame,
    WgcGeometry,
    WindowsCaptureGrabber,
    crop_bgra,
)
from aoe2_pilot.core.clock import ManualClock

HANDLE = 4242


def window(
    origin=(102, 103), size=(6, 5), title="AoE2:DE", foreground=True
):
    return WindowInfo(
        handle=HANDLE,
        title=title,
        visible=True,
        minimized=False,
        foreground=foreground,
        client_origin=origin,
        client_size=size,
    )


def frame_bytes(width, height, left=0, top=0):
    """Deterministic visible BGRX pixels; the X byte is always 0xFF."""
    data = bytearray()
    for y in range(height):
        for x in range(width):
            data.extend(((x + 1) % 251, (y + 1) % 251, 7, 0xFF))
    return bytes(data)


def expected_crop(frame, frame_size, crop):
    width, height = frame_size
    left, top, right, bottom = crop
    data = bytearray()
    for y in range(top, bottom):
        start = (y * width + left) * 4
        end = (y * width + right) * 4
        data.extend(frame[start:end])
    return bytes(data)


class FakeResolver:
    def __init__(self, windows):
        self.windows = list(windows)
        self.calls = []

    def resolve(self, spec, *, foreground_timeout_seconds=0.0):
        self.calls.append((spec, foreground_timeout_seconds))
        return self.windows[min(len(self.calls) - 1, len(self.windows) - 1)]


class FakeGeometry:
    def __init__(self, geometries):
        self.geometries = list(geometries)
        self.calls = 0

    def measure(self, handle):
        self.calls += 1
        return self.geometries[min(self.calls - 1, len(self.geometries) - 1)]


class FakeGrabber:
    def __init__(self, frame=None, error=None):
        self.frame = frame
        self.error = error
        self.calls = []

    def grab(self, handle, *, timeout_seconds):
        self.calls.append((handle, timeout_seconds))
        if self.error is not None:
            raise self.error
        return self.frame


class WgcServiceTests(unittest.TestCase):
    def service(self, *, windows=None, geometry, grabber, clock=None):
        self.clock = clock or ManualClock(5.0)
        self.resolver = FakeResolver(windows or [window(), window()])
        return WgcCaptureService(
            resolver=self.resolver,
            grabber=grabber,
            geometry=FakeGeometry(geometry),
            clock=self.clock,
        )

    def test_exact_hwnd_and_border_crop(self):
        frame = frame_bytes(12, 10)
        grabber = FakeGrabber(WgcFrame(12, 10, frame))
        service = self.service(
            geometry=[
                WgcGeometry((100, 100, 112, 110), (102, 103, 108, 108))
            ],
            grabber=grabber,
        )
        captured = service.capture(
            WindowSpec(handle=HANDLE),
            foreground_timeout_seconds=2.0,
            timeout_seconds=3.0,
        )
        self.assertEqual(captured.size, (6, 5))
        self.assertEqual(
            captured.pixels_bgra, expected_crop(frame, (12, 10), (2, 3, 8, 8))
        )
        self.assertEqual(captured.window.handle, HANDLE)
        metadata = captured.metadata
        self.assertEqual(metadata["capture_method"], "wgc_window")
        self.assertEqual(metadata["frame_size"], [12, 10])
        self.assertEqual(metadata["client_size"], [6, 5])
        self.assertEqual(metadata["crop"], [2, 3, 8, 8])
        self.assertTrue(metadata["crop_applied"])
        self.assertIn("dwm_extended_frame_bounds", metadata["geometry"])
        self.assertEqual(grabber.calls, [(HANDLE, 3.0)])
        self.assertEqual(
            self.resolver.calls, [(WindowSpec(handle=HANDLE), 2.0), (WindowSpec(handle=HANDLE), 0.0)]
        )
        self.assertEqual(captured.captured_at, 5.0)
        self.assertEqual(captured.capture_seconds, 0.0)

    def test_pure_client_frame_is_used_as_is(self):
        frame = frame_bytes(6, 5)
        service = self.service(
            windows=[window(origin=(100, 100)), window(origin=(100, 100))],
            geometry=[WgcGeometry((100, 100, 106, 105), (100, 100, 106, 105))],
            grabber=FakeGrabber(WgcFrame(6, 5, frame)),
        )
        captured = service.capture(WindowSpec(handle=HANDLE))
        self.assertEqual(captured.pixels_bgra, frame)
        self.assertFalse(captured.metadata["crop_applied"])
        self.assertEqual(captured.metadata["crop"], [0, 0, 6, 5])

    def test_frame_size_must_match_measured_bounds(self):
        service = self.service(
            geometry=[
                WgcGeometry((100, 100, 112, 110), (102, 103, 108, 108))
            ],
            grabber=FakeGrabber(WgcFrame(11, 10, frame_bytes(11, 10))),
        )
        with self.assertRaises(CaptureError) as error:
            service.capture(WindowSpec(handle=HANDLE))
        self.assertEqual(error.exception.reason, "wgc_geometry_mismatch")

    def test_client_outside_frame_bounds_is_rejected_before_grab(self):
        grabber = FakeGrabber(WgcFrame(6, 5, frame_bytes(6, 5)))
        service = self.service(
            geometry=[WgcGeometry((100, 100, 106, 105), (108, 100, 114, 105))],
            grabber=grabber,
        )
        with self.assertRaises(CaptureError) as error:
            service.capture(WindowSpec(handle=HANDLE))
        self.assertEqual(error.exception.reason, "wgc_geometry_mismatch")
        self.assertEqual(grabber.calls, [])

    def test_client_size_disagreement_is_a_mixed_dpi_rejection(self):
        service = self.service(
            geometry=[WgcGeometry((100, 100, 112, 110), (102, 103, 109, 108))],
            grabber=FakeGrabber(WgcFrame(12, 10, frame_bytes(12, 10))),
        )
        with self.assertRaises(CaptureError) as error:
            service.capture(WindowSpec(handle=HANDLE))
        self.assertEqual(error.exception.reason, "wgc_geometry_mismatch")

    def test_client_origin_disagreement_is_a_mixed_dpi_rejection(self):
        service = self.service(
            geometry=[WgcGeometry((100, 100, 112, 110), (103, 103, 109, 108))],
            grabber=FakeGrabber(WgcFrame(12, 10, frame_bytes(12, 10))),
        )
        with self.assertRaises(CaptureError) as error:
            service.capture(WindowSpec(handle=HANDLE))
        self.assertEqual(error.exception.reason, "wgc_geometry_mismatch")

    def test_blank_and_alpha_only_frames_are_rejected(self):
        black = b"".join(b"\x00\x00\x00\x00" for _ in range(120))
        alpha_only = b"".join(b"\x00\x00\x00\xff" for _ in range(120))
        for pixels in (black, alpha_only):
            with self.subTest(pixels=pixels[:8]):
                service = self.service(
                    geometry=[
                        WgcGeometry((100, 100, 112, 110), (102, 103, 108, 108))
                    ],
                    grabber=FakeGrabber(WgcFrame(12, 10, pixels)),
                )
                with self.assertRaises(CaptureError) as error:
                    service.capture(WindowSpec(handle=HANDLE))
                self.assertEqual(error.exception.reason, "capture_blank")

    def test_grab_timeout_and_native_errors_are_not_swallowed(self):
        for code in ("wgc_timeout", "wgc_native_error"):
            with self.subTest(code=code):
                service = self.service(
                    geometry=[
                        WgcGeometry((100, 100, 112, 110), (102, 103, 108, 108))
                    ],
                    grabber=FakeGrabber(error=CaptureError(code, "test failure")),
                )
                with self.assertRaises(CaptureError) as error:
                    service.capture(WindowSpec(handle=HANDLE))
                self.assertEqual(error.exception.reason, code)

    def test_window_change_after_grab_is_rejected(self):
        before = replace(window(), process_id=1234)
        for after in (replace(before, title="changed title"), replace(before, process_id=1235)):
            with self.subTest(after=after):
                service = self.service(
                    windows=[before, after],
                    geometry=[
                        WgcGeometry((100, 100, 112, 110), (102, 103, 108, 108))
                    ],
                    grabber=FakeGrabber(WgcFrame(12, 10, frame_bytes(12, 10))),
                )
                with self.assertRaises(CaptureError) as error:
                    service.capture(WindowSpec(handle=HANDLE))
                self.assertEqual(error.exception.reason, "window_changed")

    def test_geometry_provider_error_is_wrapped(self):
        class BrokenGeometry:
            def measure(self, handle):
                raise RuntimeError("dwm exploded")

        service = WgcCaptureService(
            resolver=FakeResolver([window(), window()]),
            grabber=FakeGrabber(WgcFrame(6, 5, frame_bytes(6, 5))),
            geometry=BrokenGeometry(),
            clock=ManualClock(0.0),
        )
        with self.assertRaises(CaptureError) as error:
            service.capture(WindowSpec(handle=HANDLE))
        self.assertEqual(error.exception.reason, "wgc_geometry_unavailable")


class CropBgraTests(unittest.TestCase):
    def test_crop_rows_and_columns(self):
        frame = frame_bytes(4, 3)
        cropped = crop_bgra(frame, (4, 3), (1, 1, 3, 3))
        self.assertEqual(cropped, expected_crop(frame, (4, 3), (1, 1, 3, 3)))

    def test_invalid_crop_is_rejected(self):
        with self.assertRaises(CaptureError) as error:
            crop_bgra(frame_bytes(4, 3), (4, 3), (3, 0, 5, 2))
        self.assertEqual(error.exception.reason, "wgc_geometry_mismatch")


class FakeBuffer:
    def __init__(self, width, height, pixels):
        self.shape = (height, width, 4)
        self._pixels = pixels

    def tobytes(self):
        return self._pixels


class FakeFrame:
    def __init__(self, width, height, pixels):
        self.frame_buffer = FakeBuffer(width, height, pixels)
        self.width = width
        self.height = height


class FakeControl:
    def __init__(self):
        self.stop_calls = 0
        self.threads = []

    def stop(self):
        self.stop_calls += 1
        self.threads.append(threading.current_thread().name)


class FakeCapture:
    last_kwargs = None
    last_control = None
    mode = "frame"

    def __init__(self, **kwargs):
        FakeCapture.last_kwargs = kwargs
        self.handlers = {}
        self.control = FakeControl()
        FakeCapture.last_control = self.control

    def event(self, handler):
        self.handlers[handler.__name__] = handler
        return handler

    def start(self):
        if FakeCapture.mode == "error":
            raise RuntimeError("native start failed")
        if FakeCapture.mode == "closed":
            self.handlers["on_closed"]()
            return
        if FakeCapture.mode == "late":
            frame = FakeFrame(2, 2, frame_bytes(2, 2))
            timer = threading.Timer(
                0.2,
                lambda: self.handlers["on_frame_arrived"](frame, self.control),
            )
            timer.daemon = True
            timer.start()
            return
        if FakeCapture.mode == "hang":
            return
        frame = FakeFrame(2, 2, frame_bytes(2, 2))
        self.handlers["on_frame_arrived"](frame, self.control)

    def wait(self):
        return None


def missing_module():
    raise ImportError("windows-capture is not installed")


class WindowsCaptureGrabberTests(unittest.TestCase):
    def test_uses_window_hwnd_and_copies_callback_pixels(self):
        FakeCapture.mode = "frame"
        grabber = WindowsCaptureGrabber(capture_factory=FakeCapture)
        frame = grabber.grab(HANDLE, timeout_seconds=1.0)
        self.assertEqual(
            FakeCapture.last_kwargs,
            {"window_hwnd": HANDLE, "cursor_capture": False},
        )
        self.assertEqual((frame.width, frame.height), (2, 2))
        self.assertEqual(frame.pixels_bgra, frame_bytes(2, 2))
        self.assertGreaterEqual(FakeCapture.last_control.stop_calls, 1)
        # stop() must happen inside the capture callback thread, before the
        # caller is woken; a helper-thread stop after the fact is too late.
        self.assertIn("gva-wgc-capture", FakeCapture.last_control.threads)

    def test_late_first_frame_after_timeout_still_stops(self):
        FakeCapture.mode = "late"
        grabber = WindowsCaptureGrabber(capture_factory=FakeCapture)
        with self.assertRaises(CaptureError) as error:
            grabber.grab(HANDLE, timeout_seconds=0.1)
        self.assertEqual(error.exception.reason, "wgc_timeout")
        time.sleep(0.35)
        self.assertGreaterEqual(FakeCapture.last_control.stop_calls, 1)

    def test_missing_optional_dependency_is_reported(self):
        grabber = WindowsCaptureGrabber(module_loader=missing_module)
        with self.assertRaises(CaptureError) as error:
            grabber.grab(HANDLE, timeout_seconds=1.0)
        self.assertEqual(error.exception.reason, "wgc_unavailable")
        self.assertIn("windows-capture", error.exception.detail)

    def test_timeout_is_bounded(self):
        FakeCapture.mode = "hang"
        grabber = WindowsCaptureGrabber(capture_factory=FakeCapture)
        with self.assertRaises(CaptureError) as error:
            grabber.grab(HANDLE, timeout_seconds=0.1)
        self.assertEqual(error.exception.reason, "wgc_timeout")

    def test_closed_before_frame_is_reported(self):
        FakeCapture.mode = "closed"
        grabber = WindowsCaptureGrabber(capture_factory=FakeCapture)
        with self.assertRaises(CaptureError) as error:
            grabber.grab(HANDLE, timeout_seconds=1.0)
        self.assertEqual(error.exception.reason, "wgc_closed")

    def test_native_start_error_is_reported(self):
        FakeCapture.mode = "error"
        grabber = WindowsCaptureGrabber(capture_factory=FakeCapture)
        with self.assertRaises(CaptureError) as error:
            grabber.grab(HANDLE, timeout_seconds=1.0)
        self.assertEqual(error.exception.reason, "wgc_native_error")


class DpiContextTests(unittest.TestCase):
    def test_sets_and_restores_previous_context(self):
        calls = []

        def setter(value):
            calls.append(value)
            return 1

        with DpiContext(setter, lambda: 12345, context=-4):
            self.assertEqual(calls, [-4])
        self.assertEqual(calls, [-4, 12345])

    def test_failed_set_refuses_the_capture(self):
        calls = []

        def setter(value):
            calls.append(value)
            return 0

        with self.assertRaises(CaptureError) as error:
            with DpiContext(setter, lambda: 12345, context=-4):
                self.fail("the body must not run")
        self.assertEqual(error.exception.reason, "wgc_dpi_context_failed")
        self.assertEqual(calls, [-4])

    def test_null_previous_context_refuses_the_capture(self):
        with self.assertRaises(CaptureError) as error:
            with DpiContext(lambda value: 1, lambda: None, context=-4):
                self.fail("the body must not run")
        self.assertEqual(error.exception.reason, "wgc_dpi_context_failed")

    def test_failed_restore_is_refused(self):
        calls = []

        def setter(value):
            calls.append(value)
            return 1 if value == -4 else 0

        with self.assertRaises(CaptureError) as error:
            with DpiContext(setter, lambda: 99, context=-4):
                pass
        self.assertEqual(error.exception.reason, "wgc_dpi_restore_failed")
        self.assertEqual(calls, [-4, 99])

    def test_restores_even_when_the_body_raises(self):
        calls = []

        def setter(value):
            calls.append(value)
            return 1

        with self.assertRaises(ValueError):
            with DpiContext(setter, lambda: 99, context=-4):
                raise ValueError("capture failed")
        self.assertEqual(calls, [-4, 99])


if __name__ == "__main__":
    unittest.main()
