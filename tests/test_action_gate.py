"""The shared send ladder: order, deadlines and fail-closed receipts."""

import unittest
from types import SimpleNamespace

from aoe2_pilot.adapters.aoe2.action_gate import (
    Blocked,
    CaptureFailed,
    Rejected,
    build_request,
    guarded_input,
    require_sendable,
    same_window,
    send_deadline,
    send_request,
)
from aoe2_pilot.core.clock import ManualClock
from aoe2_pilot.adapters.windows.input_types import ClickReceipt


def window(foreground=True, handle=7, origin=(10, 20), size=(800, 600), title="AoE2"):
    return SimpleNamespace(
        handle=handle,
        process_id=11,
        process="aoe2de_s.exe",
        title=title,
        client_origin=origin,
        client_size=size,
        foreground=foreground,
    )


def captured(at=0.0, **kwargs):
    win = window(**kwargs)
    size = win.client_size
    return SimpleNamespace(window=win, size=size, captured_at=at)


class FakeClicker:
    def __init__(self, receipt=None, error=None):
        self.receipt = receipt or ClickReceipt(
            "sent", code="sent", detail="", sent_count=2
        )
        self.error = error
        self.calls = []

    def _record(self, name, request):
        self.calls.append((name, request))
        if self.error is not None:
            raise self.error
        return self.receipt

    def left_click(self, request):
        return self._record("left", request)

    def right_click(self, request):
        return self._record("right", request)

    def move_cursor(self, request):
        return self._record("hover", request)

    def press_key(self, window, key, *, expires_at):
        self.calls.append(("key", key))
        return self.receipt


def recapture(pre, *, handle=None, foreground_timeout_seconds=None, capture_timeout_seconds=None):
    if callable(pre):
        return pre(handle=handle, capture_timeout_seconds=capture_timeout_seconds)
    return (None, object(), {}, 0.0, pre.captured_at, pre)


class DeadlineTest(unittest.TestCase):
    def test_ttl_and_hard_deadline_take_the_earlier_bound(self):
        shot = captured(at=100.0)
        self.assertEqual(send_deadline(shot, 10), 110.0)
        self.assertEqual(send_deadline(shot, 10, 105.0), 105.0)
        self.assertEqual(send_deadline(shot, 10, 200.0), 110.0)

    def test_foreground_and_expiry_are_separate_reasons(self):
        clock = ManualClock()
        clock.advance(5)
        with self.assertRaises(Blocked) as background:
            require_sendable(clock, captured(at=5.0, foreground=False), 15.0,
                             reasons={"foreground": "window_not_foreground"})
        self.assertEqual(background.exception.reason, "window_not_foreground")
        with self.assertRaises(Blocked) as late:
            require_sendable(clock, captured(at=0.0), 5.0,
                             reasons={"expired": "camera_frame_expired"})
        self.assertEqual(late.exception.reason, "camera_frame_expired")


class GuardedInputTest(unittest.TestCase):
    def setUp(self):
        self.clock = ManualClock()
        self.clock.advance(1.0)
        self.original = captured(at=0.0)
        self.clicker = FakeClicker()

    def run_gate(self, **overrides):
        kwargs = dict(
            clock=self.clock,
            captured=self.original,
            expires_at=9.0,
            recapture=lambda **kw: recapture(captured(at=1.0), **kw),
            clicker=self.clicker,
            action="left_click",
            point=(100, 200),
        )
        kwargs.update(overrides)
        return guarded_input(**kwargs)

    def test_one_click_with_the_captured_geometry(self):
        receipt, pre = self.run_gate()
        self.assertEqual(receipt.status, "sent")
        self.assertEqual([call[0] for call in self.clicker.calls], ["left"])
        request = self.clicker.calls[0][1]
        self.assertEqual(request.image_point, (100, 200))
        self.assertEqual(request.handle, 7)
        self.assertEqual(request.expires_at, 9.0)
        self.assertEqual(pre.captured_at, 1.0)

    def test_latest_frame_can_move_the_click_point_without_extending_the_deadline(self):
        seen = []

        def resolve(pre, image):
            seen.append(pre.captured_at)
            return (110, 205)

        receipt, _ = self.run_gate(resolve_point=resolve)
        self.assertEqual(receipt.status, "sent")
        self.assertEqual(seen, [1.0])
        self.assertEqual(self.clicker.calls[0][1].image_point, (110, 205))
        self.assertEqual(self.clicker.calls[0][1].expires_at, 9.0)

    def test_resolver_running_past_the_deadline_sends_nothing(self):
        def resolve(pre, image):
            self.clock.advance(9)
            return (110, 205)

        with self.assertRaises(Blocked) as caught:
            self.run_gate(resolve_point=resolve)
        self.assertEqual(caught.exception.reason, "frame_expired")
        self.assertFalse(self.clicker.calls)

    def test_backend_exception_is_uncertain_and_never_retried(self):
        self.clicker = FakeClicker(error=RuntimeError("boom"))
        receipt, _pre = self.run_gate()
        self.assertEqual(receipt.status, "uncertain")
        self.assertEqual(len(self.clicker.calls), 1)
        self.assertIn("boom", receipt.detail)

    def test_capture_failure_keeps_the_cause_reason(self):
        def failing(**_kwargs):
            error = RuntimeError("no frame")
            error.reason = "wgc_timeout"
            raise error

        with self.assertRaises(CaptureFailed) as caught:
            self.run_gate(recapture=failing)
        self.assertEqual(caught.exception.stop_reason, "wgc_timeout")
        self.assertEqual(self.clicker.calls, [])

    def test_window_change_blocks_before_sending(self):
        with self.assertRaises(Blocked) as caught:
            self.run_gate(recapture=lambda **kw: recapture(captured(at=1.0, handle=8), **kw))
        self.assertEqual(caught.exception.reason, "pre_click_window_changed")
        self.assertEqual(self.clicker.calls, [])

    def test_older_pre_capture_is_expired(self):
        with self.assertRaises(Blocked) as caught:
            self.run_gate(recapture=lambda **kw: recapture(captured(at=-1.0), **kw))
        self.assertEqual(caught.exception.reason, "frame_expired")
        self.assertEqual(self.clicker.calls, [])

    def test_mode_validation_becomes_a_rejection(self):
        with self.assertRaises(Rejected) as caught:
            self.run_gate(validate=lambda pre, image: ("point_outside_game_controls", "outside"))
        self.assertEqual(caught.exception.problem, "point_outside_game_controls")
        self.assertEqual(self.clicker.calls, [])

    def test_deadline_reached_during_capture_sends_nothing(self):
        def slow(**_kwargs):
            self.clock.advance(20)
            pre = captured(at=1.0)
            return (None, object(), {}, 0.0, pre.captured_at, pre)

        with self.assertRaises(Blocked) as caught:
            self.run_gate(recapture=slow)
        self.assertEqual(caught.exception.reason, "frame_expired")
        self.assertEqual(self.clicker.calls, [])

    def test_pending_state_is_written_before_the_backend_runs(self):
        order = []
        self.clicker = FakeClicker()
        original = self.clicker.left_click

        def observed(request):
            order.append("send")
            return original(request)

        self.clicker.left_click = observed
        self.run_gate(before_send=lambda: order.append("pending"))
        self.assertEqual(order, ["pending", "send"])

    def test_hover_and_hotkey_use_the_same_ladder(self):
        receipt, _pre = self.run_gate(action="hover")
        self.assertEqual(self.clicker.calls[0][0], "hover")
        self.assertEqual(receipt.status, "sent")

    def test_press_key_sends_no_cursor_request(self):
        self.run_gate(action="press_key", key="H")
        self.assertEqual(self.clicker.calls[0], ("key", "H"))


class SameWindowTest(unittest.TestCase):
    def test_geometry_title_or_foreground_change_is_not_the_same_window(self):
        base = captured(at=0.0)
        self.assertTrue(same_window(base, captured(at=1.0)))
        self.assertFalse(same_window(base, captured(at=1.0, foreground=False)))
        self.assertFalse(same_window(base, captured(at=1.0, handle=8)))
        self.assertFalse(same_window(base, captured(at=1.0, origin=(11, 20))))
        self.assertFalse(same_window(base, captured(at=1.0, title="Other")))


class SplitSendTest(unittest.TestCase):
    """Callers that need "never built" apart from "send failed" use the parts."""

    def test_build_failure_raises_and_sends_nothing(self):
        clicker = FakeClicker()
        with self.assertRaises(ValueError):
            build_request(captured(), ("x", 200), 9.0)
        self.assertEqual(clicker.calls, [])

    def test_send_request_keeps_the_callers_reason_code(self):
        clicker = FakeClicker(error=RuntimeError("boom"))
        request = build_request(captured(), (1, 2), 9.0)
        receipt = send_request(
            clicker,
            request,
            action="right_click",
            reasons={"input_error": "right_input_exception"},
        )
        self.assertEqual(receipt.status, "uncertain")
        self.assertEqual(receipt.code, "right_input_exception")
        self.assertEqual(len(clicker.calls), 1)


if __name__ == "__main__":
    unittest.main()
