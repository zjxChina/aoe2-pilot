"""Read-only window capture: matching, validation, failure modes and cleanup."""

import ctypes
from dataclasses import replace
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from aoe2_pilot.adapters.windows.capture import (
    CaptureError,
    CapturedWindow,
    Win32CaptureBackend,
    WindowCapture,
    WindowInfo,
    WindowSpec,
    _process_basename,
)
from aoe2_pilot.core.clock import ManualClock


class Win32WindowEnumerationTests(unittest.TestCase):
    def test_title_lookup_only_queries_the_matching_window_after_enumeration(self):
        events = []

        def enum_windows(visit, extra):
            for handle in (1, 2):
                self.assertTrue(visit(handle, extra))
            events.append("enumerated")

        def process_name(pid):
            events.append(pid)
            return "aoe2de_s.exe"

        gui = SimpleNamespace(
            GetForegroundWindow=lambda: 2,
            GetWindowText=lambda handle: "Unrelated window" if handle == 1 else "AoE2:DE",
            GetClientRect=Mock(return_value=(0, 0, 1920, 1080)),
            ClientToScreen=lambda _, point: point,
            IsWindowVisible=lambda _: True,
            IsIconic=lambda _: False,
            EnumWindows=enum_windows,
        )
        process = SimpleNamespace(GetWindowThreadProcessId=lambda handle: (0, handle))
        with (
            patch.dict("sys.modules", win32gui=gui, win32process=process),
            patch("aoe2_pilot.adapters.windows.capture._process_basename", side_effect=process_name),
        ):
            game = WindowCapture(Win32CaptureBackend(), ManualClock()).resolve(WindowSpec(title="AoE2:DE"))
        gui.GetClientRect.assert_called_once_with(2)
        self.assertEqual(events, ["enumerated", 2])
        self.assertEqual(game.client_size, (1920, 1080))

    def test_handle_lookup_skips_enumeration_and_rejects_disappeared_windows(self):
        gui = SimpleNamespace(
            IsWindow=Mock(return_value=True),
            GetAncestor=lambda handle, _: handle,
            GetForegroundWindow=lambda: 2,
            GetWindowText=lambda _: "AoE2:DE",
            GetClientRect=lambda _: (0, 0, 1920, 1080),
            ClientToScreen=lambda _, point: point,
            IsWindowVisible=lambda _: True,
            IsIconic=lambda _: False,
            EnumWindows=Mock(),
        )
        process = SimpleNamespace(GetWindowThreadProcessId=lambda handle: (0, 1234))
        capture = WindowCapture(Win32CaptureBackend(), ManualClock())
        spec = WindowSpec(handle=2)
        with (
            patch.dict("sys.modules", win32gui=gui, win32process=process),
            patch("aoe2_pilot.adapters.windows.capture._process_basename", return_value="aoe2de_s.exe") as basename,
        ):
            window = capture.resolve(spec)
            self.assertEqual((window.process_id, window.process), (1234, "aoe2de_s.exe"))
            gui.IsWindow.return_value = False
            with self.assertRaises(CaptureError) as error:
                capture.resolve(spec)
        self.assertEqual(error.exception.reason, "window_not_found")
        gui.EnumWindows.assert_not_called()
        basename.assert_called_once_with(1234)

    def test_process_image_query_releases_the_handle_on_success_and_failure(self):
        def query(_handle, _flags, buffer, _length):
            buffer.value = r"C:\游戏\AoE2DE_s.exe"
            return 1

        native = Mock(side_effect=query)
        kernel = SimpleNamespace(QueryFullProcessImageNameW=native)
        api = SimpleNamespace(OpenProcess=Mock(return_value=42), CloseHandle=Mock())
        constants = SimpleNamespace(PROCESS_QUERY_LIMITED_INFORMATION=0x1000)
        with (
            patch.object(ctypes, "windll", SimpleNamespace(kernel32=kernel), create=True),
            patch.dict("sys.modules", win32api=api, win32con=constants),
        ):
            self.assertEqual(_process_basename(1234), "aoe2de_s.exe")
            native.side_effect = None
            native.return_value = 0
            self.assertEqual(_process_basename(1234), "")
        self.assertEqual([call.args for call in api.OpenProcess.call_args_list], [(0x1000, False, 1234)] * 2)
        self.assertEqual([call.args for call in api.CloseHandle.call_args_list], [(42,)] * 2)


def window(
    handle=1,
    title="AoE2:DE",
    *,
    visible=True,
    minimized=False,
    foreground=True,
    origin=(0, 0),
    size=(2, 2),
):
    return WindowInfo(
        handle=handle,
        title=title,
        visible=visible,
        minimized=minimized,
        foreground=foreground,
        client_origin=origin,
        client_size=size,
    )


class FakeSession:
    def __init__(self, backend):
        self.backend = backend
        self.closed = 0

    def read_bgra(self):
        self.backend.reads += 1
        if self.backend.read_error is not None:
            raise self.backend.read_error
        if self.backend.on_read is not None:
            self.backend.on_read()
        self.backend.finish_read()
        return self.backend.pixels

    def close(self):
        self.closed += 1


class FakeBackend:
    def __init__(
        self,
        windows,
        *,
        pixels=None,
        read_error=None,
        open_error=None,
        on_read=None,
        windows_after_read=None,
        foreground_after=None,
    ):
        self.windows = list(windows)
        self.pixels = pixels
        self.read_error = read_error
        self.open_error = open_error
        self.on_read = on_read
        self.windows_after_read = windows_after_read
        self.foreground_after = foreground_after
        self.list_calls = 0
        self.reads = 0
        self.sessions = []

    def list_windows(self, spec):
        self.list_calls += 1
        rows = list(self.windows)
        if self.foreground_after is not None and self.list_calls > self.foreground_after:
            rows = [replace(row, foreground=True) for row in rows]
        return tuple(rows)

    def open_client_dc(self, handle):
        if self.open_error is not None:
            raise self.open_error
        session = FakeSession(self)
        self.sessions.append(session)
        return session

    def finish_read(self):
        if self.windows_after_read is not None:
            self.windows = list(self.windows_after_read)


class WindowSpecTests(unittest.TestCase):
    def test_requires_exactly_one_identifier(self):
        with self.assertRaises(ValueError):
            WindowSpec()
        with self.assertRaises(ValueError):
            WindowSpec(handle=1, title="AoE2")
        for handle in (0, -1, "1", True):
            with self.subTest(handle=handle):
                with self.assertRaises(ValueError):
                    WindowSpec(handle=handle)
        for title in ("", None):
            if title is None:
                continue
            with self.assertRaises(ValueError):
                WindowSpec(title=title)

    def test_matches_handle_or_exact_title(self):
        self.assertTrue(WindowSpec(handle=7).matches(window(handle=7)))
        self.assertFalse(WindowSpec(handle=8).matches(window(handle=7)))
        self.assertTrue(WindowSpec(title="AoE2:DE").matches(window()))
        self.assertFalse(WindowSpec(title="aoe2:de").matches(window()))


class ResolveTests(unittest.TestCase):
    def setUp(self):
        self.clock = ManualClock(5.0)

    def resolve(self, backend, spec):
        return WindowCapture(backend, self.clock).resolve(spec)

    def test_unique_exact_title(self):
        backend = FakeBackend([window(), window(handle=2, title="Other")])
        self.assertEqual(self.resolve(backend, WindowSpec(title="AoE2:DE")).handle, 1)

    def test_missing_and_ambiguous_windows_are_rejected(self):
        with self.assertRaises(CaptureError) as missing:
            self.resolve(FakeBackend([window()]), WindowSpec(handle=99))
        self.assertEqual(missing.exception.reason, "window_not_found")
        ambiguous = FakeBackend([window(handle=1), window(handle=2)])
        with self.assertRaises(CaptureError) as error:
            self.resolve(ambiguous, WindowSpec(title="AoE2:DE"))
        self.assertEqual(error.exception.reason, "window_ambiguous")

    def test_window_state_checks(self):
        cases = (
            ({"visible": False}, "window_not_visible"),
            ({"minimized": True}, "window_minimized"),
            ({"foreground": False}, "window_not_foreground"),
            ({"size": (0, 2)}, "client_area_invalid"),
        )
        for overrides, reason in cases:
            with self.subTest(reason=reason):
                backend = FakeBackend([window(**overrides)])
                with self.assertRaises(CaptureError) as error:
                    self.resolve(backend, WindowSpec(handle=1))
                self.assertEqual(error.exception.reason, reason)


class CaptureTests(unittest.TestCase):
    def setUp(self):
        self.clock = ManualClock(5.0)

    def capture(self, backend, spec=None):
        return WindowCapture(backend, self.clock).capture(spec or WindowSpec(handle=1))

    def test_success_records_time_and_closes_session(self):
        backend = FakeBackend([window(size=(2, 2))], pixels=b"\x01" * 16)
        captured = self.capture(backend)
        self.assertIsInstance(captured, CapturedWindow)
        self.assertEqual(captured.size, (2, 2))
        self.assertEqual(captured.pixels_bgra, b"\x01" * 16)
        self.assertEqual(captured.captured_at, 5.0)
        self.assertEqual(captured.capture_seconds, 0.0)
        self.assertEqual(backend.sessions[0].closed, 1)

    def test_capture_time_is_stamped_at_the_read(self):
        backend = FakeBackend(
            [window(size=(1, 1))],
            pixels=b"\x02" * 4,
            on_read=lambda: self.clock.advance(0.25),
        )
        captured = self.capture(backend)
        self.assertAlmostEqual(captured.captured_at, 5.25)
        self.assertAlmostEqual(captured.capture_seconds, 0.25)

    def test_blank_capture_is_rejected(self):
        backend = FakeBackend([window(size=(2, 2))], pixels=b"\x00" * 16)
        with self.assertRaises(CaptureError) as error:
            self.capture(backend)
        self.assertEqual(error.exception.reason, "capture_blank")
        self.assertEqual(backend.sessions[0].closed, 1)

    def test_alpha_only_capture_is_blank(self):
        # BGRX pixels with only the X/alpha byte set are still an empty capture.
        backend = FakeBackend(
            [window(size=(2, 2))], pixels=b"\x00\x00\x00\xff" * 4
        )
        with self.assertRaises(CaptureError) as error:
            self.capture(backend)
        self.assertEqual(error.exception.reason, "capture_blank")

    def test_nonzero_colour_channel_is_accepted(self):
        backend = FakeBackend(
            [window(size=(2, 2))], pixels=b"\x01\x00\x00\x00" * 4
        )
        captured = self.capture(backend)
        self.assertEqual(captured.pixels_bgra, b"\x01\x00\x00\x00" * 4)

    def test_foreground_wait_can_succeed_without_activating(self):
        backend = FakeBackend(
            [window(size=(2, 2), foreground=False)],
            pixels=b"\x01" * 16,
            foreground_after=1,
        )
        capture = WindowCapture(backend, self.clock, foreground_poll_seconds=0.25)
        captured = capture.capture(
            WindowSpec(handle=1), foreground_timeout_seconds=2.0
        )
        self.assertTrue(captured.window.foreground)
        self.assertEqual(self.clock.sleeps, [0.25])
        self.assertEqual(backend.sessions[0].closed, 1)

    def test_foreground_wait_times_out_without_capture(self):
        backend = FakeBackend(
            [window(size=(2, 2), foreground=False)], pixels=b"\x01" * 16
        )
        capture = WindowCapture(backend, self.clock, foreground_poll_seconds=0.25)
        with self.assertRaises(CaptureError) as error:
            capture.capture(
                WindowSpec(handle=1), foreground_timeout_seconds=0.5
            )
        self.assertEqual(error.exception.reason, "window_not_foreground")
        self.assertEqual(self.clock.sleeps, [0.25, 0.25])
        self.assertEqual(backend.sessions, [])

    def test_size_mismatch_is_rejected_and_closed(self):
        backend = FakeBackend([window(size=(2, 2))], pixels=b"\x01" * 8)
        with self.assertRaises(CaptureError) as error:
            self.capture(backend)
        self.assertEqual(error.exception.reason, "capture_size_mismatch")
        self.assertEqual(backend.sessions[0].closed, 1)

    def test_read_failure_is_reported_and_closed(self):
        backend = FakeBackend(
            [window(size=(2, 2))],
            pixels=b"",
            read_error=RuntimeError("blit exploded"),
        )
        with self.assertRaises(CaptureError) as error:
            self.capture(backend)
        self.assertEqual(error.exception.reason, "capture_failed")
        self.assertIn("blit exploded", error.exception.detail)
        self.assertEqual(backend.sessions[0].closed, 1)

    def test_open_failure_is_reported(self):
        backend = FakeBackend([window()], open_error=RuntimeError("no DC"))
        with self.assertRaises(CaptureError) as error:
            self.capture(backend)
        self.assertEqual(error.exception.reason, "capture_failed")
        self.assertEqual(backend.sessions, [])

    def test_window_moved_during_capture_is_rejected(self):
        backend = FakeBackend(
            [window(origin=(0, 0), size=(2, 2))],
            pixels=b"\x01" * 16,
            on_read=lambda: setattr(backend, "windows_after_read", [window(origin=(10, 0))]),
        )
        with self.assertRaises(CaptureError) as error:
            self.capture(backend)
        self.assertEqual(error.exception.reason, "window_changed")
        self.assertEqual(backend.sessions[0].closed, 1)

    def test_foreground_loss_during_capture_is_rejected(self):
        backend = FakeBackend(
            [window(size=(2, 2))],
            pixels=b"\x01" * 16,
            on_read=lambda: setattr(
                backend, "windows_after_read", [window(size=(2, 2), foreground=False)]
            ),
        )
        with self.assertRaises(CaptureError) as error:
            self.capture(backend)
        self.assertEqual(error.exception.reason, "window_not_foreground")
        self.assertEqual(backend.sessions[0].closed, 1)


if __name__ == "__main__":
    unittest.main()
