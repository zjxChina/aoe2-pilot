"""Windows click backend: pywin32 cursor receipts, re-checks, one left down/up."""

import unittest

from aoe2_pilot.adapters.windows.input_types import ClickRequest
from aoe2_pilot.adapters.windows.input import (
    INPUT_KEYBOARD, KEYEVENTF_KEYUP, _Win32Platform, Win32ClickBackend,
)

HANDLE = 777
PID = 4321
ORIGIN = (100, 100)
SIZE = (200, 100)


def request(**overrides):
    values = {
        "handle": HANDLE,
        "process_id": PID,
        "process": "aoe2de_s.exe",
        "client_origin": ORIGIN,
        "client_size": SIZE,
        "image_point": (10, 20),
        "expires_at": 100.0,
    }
    values.update(overrides)
    return ClickRequest(**values)


class FakePlatform:
    def __init__(self):
        self.window = True
        self.foreground = HANDLE
        self.pid = PID
        self.name = "aoe2de_s.exe"
        self.origin = ORIGIN
        self.size = SIZE
        self.hit = HANDLE
        self.held = ()
        self.set_cursor_ok = True
        self.set_cursor_error = None
        self.cursor = (0, 0)
        self.cursor_override = None
        self.down_up_count = 2
        self.up_count = 1
        self.right_down_up_count = 2
        self.right_up_count = 1
        self.calls = []
        self.after_move = None

    def is_window(self, handle):
        return self.window

    def foreground_handle(self):
        return self.foreground

    def process_id(self, handle):
        return self.pid

    def process_name(self, process_id):
        return self.name

    def client_origin(self, handle):
        return self.origin

    def client_size(self, handle):
        return self.size

    def root_at(self, point):
        return self.hit

    def keys_down(self):
        return self.held

    def set_cursor(self, point):
        self.calls.append(("set_cursor", point))
        if self.set_cursor_error is not None:
            raise self.set_cursor_error
        if not self.set_cursor_ok:
            return False
        self.cursor = point
        if self.after_move is not None:
            self.after_move(self)
        return True

    def cursor_pos(self):
        if self.cursor_override is not None:
            return self.cursor_override
        return self.cursor

    def send_left_down_up(self):
        self.calls.append(("send_down_up",))
        return self.down_up_count

    def send_left_up(self):
        self.calls.append(("send_up",))
        return self.up_count

    def send_right_down_up(self):
        self.calls.append(("send_right_down_up",))
        return self.right_down_up_count

    def send_right_up(self):
        self.calls.append(("send_right_up",))
        return self.right_up_count


class ClickBackendTests(unittest.TestCase):
    def backend(self, platform, now=0.0):
        return Win32ClickBackend(platform=platform, clock=lambda: now)

    def test_sends_one_pair_after_checks(self):
        platform = FakePlatform()
        receipt = self.backend(platform).left_click(request())
        self.assertEqual(receipt.status, "sent")
        self.assertEqual(receipt.sent_count, 2)
        self.assertTrue(receipt.down_sent and receipt.up_sent)
        self.assertEqual(
            [call[0] for call in platform.calls], ["set_cursor", "send_down_up"]
        )
        self.assertEqual(platform.calls[0][1], (110, 120))

    def test_hover_checks_window_and_sends_no_button_events(self):
        platform = FakePlatform()
        receipt = self.backend(platform).move_cursor(request())
        self.assertEqual(receipt.code, "cursor_moved")
        self.assertEqual(platform.calls, [("set_cursor", (110, 120))])
        platform.after_move = lambda state: setattr(state, "foreground", 123)
        receipt = self.backend(platform).move_cursor(request())
        self.assertEqual(receipt.code, "window_not_foreground")
        self.assertEqual(platform.calls, [("set_cursor", (110, 120))] * 2)

    def test_only_exactly_two_events_are_sent(self):
        platform = FakePlatform()
        platform.down_up_count = 2
        self.assertEqual(self.backend(platform).left_click(request()).status, "sent")

    def test_zero_sendinput_is_rejected(self):
        platform = FakePlatform()
        platform.down_up_count = 0
        receipt = self.backend(platform).left_click(request())
        self.assertEqual(receipt.status, "rejected")
        self.assertEqual(receipt.code, "sendinput_failed")
        self.assertFalse(receipt.down_sent)

    def test_partial_send_sends_only_one_up_and_never_another_down(self):
        platform = FakePlatform()
        platform.down_up_count = 1
        receipt = self.backend(platform).left_click(request())
        self.assertEqual(receipt.status, "uncertain")
        self.assertEqual(receipt.code, "partial_input")
        self.assertTrue(receipt.down_sent)
        self.assertTrue(receipt.up_sent)
        self.assertEqual(
            [call[0] for call in platform.calls],
            ["set_cursor", "send_down_up", "send_up"],
        )

    def test_unknown_send_count_is_uncertain(self):
        platform = FakePlatform()
        platform.down_up_count = 3
        receipt = self.backend(platform).left_click(request())
        self.assertEqual(receipt.status, "uncertain")
        self.assertEqual(receipt.code, "unexpected_input_count")
        self.assertNotIn(("send_up",), platform.calls)

    def test_sendinput_exception_is_uncertain(self):
        platform = FakePlatform()

        def explode():
            raise OSError("SendInput failed")

        platform.send_left_down_up = explode
        receipt = self.backend(platform).left_click(request())
        self.assertEqual(receipt.status, "uncertain")
        self.assertEqual(receipt.code, "input_exception")

    def test_wrong_process_or_pid_is_rejected(self):
        cases = (
            ({"pid": PID + 1}, "process_id_mismatch"),
            ({"name": "notepad.exe"}, "process_not_aoe2"),
            ({"name": "aoe2de_s.exe "}, "process_not_aoe2"),
            ({"name": ""}, "process_unverified"),
        )
        for changes, code in cases:
            with self.subTest(code=code):
                platform = FakePlatform()
                for key, value in changes.items():
                    setattr(platform, key, value)
                receipt = self.backend(platform).left_click(request())
                self.assertEqual(receipt.status, "rejected")
                self.assertEqual(receipt.code, code)
                self.assertNotIn(("send_down_up",), platform.calls)

    def test_window_state_and_geometry_are_rechecked(self):
        cases = (
            ({"window": False}, "window_missing"),
            ({"foreground": 123}, "window_not_foreground"),
            ({"size": (199, 100)}, "client_size_changed"),
            ({"origin": (99, 100)}, "client_origin_changed"),
            ({"hit": 999}, "hit_test_mismatch"),
            ({"held": ("ctrl",)}, "modifier_or_button_held"),
            ({"held": ("left_button",)}, "modifier_or_button_held"),
        )
        for changes, code in cases:
            with self.subTest(code=code):
                platform = FakePlatform()
                for key, value in changes.items():
                    setattr(platform, key, value)
                receipt = self.backend(platform).left_click(request())
                self.assertEqual(receipt.status, "rejected")
                self.assertEqual(receipt.code, code)
                self.assertNotIn(("send_down_up",), platform.calls)

    def test_expired_request_is_rejected(self):
        platform = FakePlatform()
        receipt = self.backend(platform, now=100.0).left_click(request(expires_at=100.0))
        self.assertEqual(receipt.status, "rejected")
        self.assertEqual(receipt.code, "request_expired")
        self.assertNotIn(("send_down_up",), platform.calls)

    def test_cursor_move_failure_blocks_the_click(self):
        platform = FakePlatform()
        platform.set_cursor_ok = False
        receipt = self.backend(platform).left_click(request())
        self.assertEqual(receipt.status, "rejected")
        self.assertEqual(receipt.code, "cursor_move_failed")
        self.assertNotIn(("send_down_up",), platform.calls)

    def test_cursor_exception_blocks_the_click(self):
        platform = FakePlatform()
        platform.set_cursor_error = OSError("SetCursorPos failed")
        receipt = self.backend(platform).left_click(request())
        self.assertEqual(receipt.status, "rejected")
        self.assertEqual(receipt.code, "cursor_move_failed")
        self.assertNotIn(("send_down_up",), platform.calls)

    def test_cursor_position_mismatch_blocks_the_click(self):
        platform = FakePlatform()
        # SetCursorPos "succeeds" but GetCursorPos reports another position.
        platform.cursor_override = (110, 121)
        receipt = self.backend(platform).left_click(request())
        self.assertEqual(receipt.status, "rejected")
        self.assertEqual(receipt.code, "cursor_move_mismatch")
        self.assertNotIn(("send_down_up",), platform.calls)

    def test_unreadable_cursor_blocks_the_click(self):
        platform = FakePlatform()
        platform.cursor_override = None
        platform.cursor_pos = lambda: None
        receipt = self.backend(platform).left_click(request())
        self.assertEqual(receipt.status, "rejected")
        self.assertEqual(receipt.code, "cursor_position_unreadable")
        self.assertNotIn(("send_down_up",), platform.calls)

    def test_state_is_rechecked_after_cursor_move(self):
        platform = FakePlatform()

        def lose_foreground(state):
            state.foreground = 999

        platform.after_move = lose_foreground
        receipt = self.backend(platform).left_click(request())
        self.assertEqual(receipt.status, "rejected")
        self.assertEqual(receipt.code, "window_not_foreground")
        self.assertNotIn(("send_down_up",), platform.calls)

    def test_cursor_is_rechecked_immediately_before_send(self):
        platform = FakePlatform()
        seen = {"calls": 0}

        def drift_during_post_move_verify(point):
            # The cursor still matched on read-back, then moved during the full
            # post-move verification. The tight pre-send check must reject.
            seen["calls"] += 1
            if seen["calls"] == 2:
                platform.cursor = (110, 121)
            return platform.hit

        platform.root_at = drift_during_post_move_verify
        receipt = self.backend(platform).left_click(request())
        self.assertEqual(receipt.status, "rejected")
        self.assertEqual(receipt.code, "cursor_moved_before_send")
        self.assertNotIn(("send_down_up",), platform.calls)


class FakeWin32Api:
    """pywin32 convention: SetCursorPos returns None and raises on failure."""

    def __init__(self):
        self.cursor = (0, 0)
        self.set_calls = []
        self.fail = False

    def SetCursorPos(self, point):
        self.set_calls.append(point)
        if self.fail:
            raise OSError("SetCursorPos failed")
        self.cursor = point
        return None

    def GetCursorPos(self):
        return self.cursor

    def GetAsyncKeyState(self, code):
        return 0


class FakeGui:
    def __init__(self):
        self.origin = ORIGIN
        self.size = SIZE

    def IsWindow(self, handle):
        return True

    def GetForegroundWindow(self):
        return HANDLE

    def GetWindowThreadProcessId(self, handle):
        return (1, PID)

    def ClientToScreen(self, handle, point):
        return (self.origin[0] + point[0], self.origin[1] + point[1])

    def GetClientRect(self, handle):
        return (0, 0, self.size[0], self.size[1])

    def WindowFromPoint(self, point):
        return HANDLE

    def GetAncestor(self, handle, flag):
        return handle


class FakeProcessModule:
    def GetWindowThreadProcessId(self, handle):
        return (1, PID)


class FakeUser32:
    def __init__(self):
        self.events = []
        self.count = 2

    def SendInput(self, count, events, size):
        self.events.extend(events)
        return self.count


class RightClickBackendTests(unittest.TestCase):
    def backend(self, platform, now=0.0):
        return Win32ClickBackend(platform=platform, clock=lambda: now)

    def test_right_sends_one_pair_after_checks(self):
        platform = FakePlatform()
        receipt = self.backend(platform).right_click(request())
        self.assertEqual(receipt.status, "sent")
        self.assertEqual(receipt.sent_count, 2)
        self.assertEqual(
            [call[0] for call in platform.calls],
            ["set_cursor", "send_right_down_up"],
        )
        self.assertNotIn(("send_down_up",), platform.calls)

    def test_zero_right_sendinput_is_rejected(self):
        platform = FakePlatform()
        platform.right_down_up_count = 0
        receipt = self.backend(platform).right_click(request())
        self.assertEqual(receipt.status, "rejected")
        self.assertEqual(receipt.code, "sendinput_failed")
        self.assertFalse(receipt.down_sent)

    def test_partial_right_sends_only_one_right_up(self):
        platform = FakePlatform()
        platform.right_down_up_count = 1
        receipt = self.backend(platform).right_click(request())
        self.assertEqual(receipt.status, "uncertain")
        self.assertEqual(receipt.code, "partial_input")
        self.assertTrue(receipt.down_sent)
        self.assertEqual(
            [call[0] for call in platform.calls],
            ["set_cursor", "send_right_down_up", "send_right_up"],
        )
        self.assertNotIn(("send_down_up",), platform.calls)
        self.assertNotIn(("send_up",), platform.calls)

    def test_right_uses_the_same_rechecks(self):
        platform = FakePlatform()
        platform.foreground = 123
        receipt = self.backend(platform).right_click(request())
        self.assertEqual(receipt.status, "rejected")
        self.assertEqual(receipt.code, "window_not_foreground")
        self.assertNotIn(("send_right_down_up",), platform.calls)


class NativePlatformTests(unittest.TestCase):
    """Exercise the real _Win32Platform wrapper with fakes, no actual input."""

    def make_platform(self):
        api = FakeWin32Api()
        user32 = FakeUser32()

        class Platform(_Win32Platform):
            def process_name(self, process_id):
                return "aoe2de_s.exe"

        platform = Platform(
            api=api,
            gui=FakeGui(),
            process=FakeProcessModule(),
            user32=user32,
        )
        return platform, api, user32

    def test_set_cursorpos_none_is_success_and_reads_back_position(self):
        platform, api, _user32 = self.make_platform()
        self.assertTrue(platform.set_cursor((110, 120)))
        self.assertEqual(platform.cursor_pos(), (110, 120))
        self.assertEqual(api.set_calls, [(110, 120)])

    def test_set_cursorpos_exception_is_failure(self):
        platform, api, _user32 = self.make_platform()
        api.fail = True
        self.assertFalse(platform.set_cursor((110, 120)))

    def test_backend_sends_exactly_one_pair_via_native_wrapper(self):
        platform, api, user32 = self.make_platform()
        receipt = Win32ClickBackend(platform=platform, clock=lambda: 0.0).left_click(
            request(expires_at=100.0)
        )
        self.assertEqual(receipt.status, "sent")
        self.assertEqual(receipt.sent_count, 2)
        self.assertEqual(api.set_calls, [(110, 120)])
        self.assertEqual(len(user32.events), 2)
        from aoe2_pilot.adapters.windows.input import (
            MOUSEEVENTF_LEFTDOWN,
            MOUSEEVENTF_LEFTUP,
        )

        self.assertEqual(user32.events[0].mi.dwFlags, MOUSEEVENTF_LEFTDOWN)
        self.assertEqual(user32.events[1].mi.dwFlags, MOUSEEVENTF_LEFTUP)

    def test_backend_sends_exactly_one_right_pair_via_native_wrapper(self):
        platform, api, user32 = self.make_platform()
        receipt = Win32ClickBackend(platform=platform, clock=lambda: 0.0).right_click(
            request(expires_at=100.0)
        )
        self.assertEqual(receipt.status, "sent")
        self.assertEqual(api.set_calls, [(110, 120)])
        self.assertEqual(len(user32.events), 2)
        from aoe2_pilot.adapters.windows.input import (
            MOUSEEVENTF_RIGHTDOWN,
            MOUSEEVENTF_RIGHTUP,
        )

        self.assertEqual(user32.events[0].mi.dwFlags, MOUSEEVENTF_RIGHTDOWN)
        self.assertEqual(user32.events[1].mi.dwFlags, MOUSEEVENTF_RIGHTUP)

    def test_hotkey_uses_a_keyboard_pair_without_moving_the_cursor(self):
        for key, code in (("Q", 0x51), ("Escape", 0x1B)):
            with self.subTest(key=key):
                platform, api, user32 = self.make_platform()
                backend = Win32ClickBackend(platform=platform, clock=lambda: 0.0)
                receipt = backend.press_key(request(), key, expires_at=100.0)
                self.assertEqual(receipt.status, "sent")
                self.assertEqual(api.set_calls, [])
                self.assertEqual(
                    [(event.type, event.ki.wVk, event.ki.dwFlags) for event in user32.events],
                    [(INPUT_KEYBOARD, code, 0), (INPUT_KEYBOARD, code, KEYEVENTF_KEYUP)],
                )

    def test_hotkey_checks_focus_held_keys_and_deadline(self):
        for reason in ("window_not_foreground", "hotkey_already_held", "request_expired"):
            with self.subTest(reason=reason):
                platform, _, user32 = self.make_platform()
                now = 0.0
                if reason == "window_not_foreground":
                    platform.foreground_handle = lambda: 123
                elif reason == "hotkey_already_held":
                    platform.key_down = lambda code: code == 0x51
                else:
                    now = 100.0
                receipt = Win32ClickBackend(platform=platform, clock=lambda: now).press_key(
                    request(), "Q", expires_at=100.0
                )
                self.assertEqual(receipt.code, reason)
                self.assertEqual(user32.events, [])


if __name__ == "__main__":
    unittest.main()
