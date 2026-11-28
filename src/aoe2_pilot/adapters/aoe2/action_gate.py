"""One shared guard ladder for sending input to a captured game window.

Every mode that sends input repeated the same checks in the same order: the
capture still has to be the locked window, the window has to be foreground,
the frame has to be inside its TTL and any hard budget, the pre-click capture
has to come from the same window and not be older, the mode's own extra check
has to pass on that pre-click frame, and the clock still has to be inside the
deadline when the input goes out.

This module owns that order and the deadline arithmetic once. A mode keeps its
own reason names and its own extra checks:

* ``Blocked`` means "do not send, keep running": the mode records its reason.
* ``CaptureFailed`` means the pre-click capture itself failed, which some modes
  treat as a stop condition and others as a rejected round.

Sending is behind the same interface as ``SelectionService``: the caller passes
a clicker with ``left_click``/``right_click``/``move_cursor``/``press_key`` and
an already-validated ``ClickCapturedFrame``. An input backend exception is not
a dead end: the receipt comes back ``uncertain``, never a silent retry.
"""

from __future__ import annotations

from aoe2_pilot.adapters.windows.input_types import ClickReceipt, ClickRequest


class Blocked(Exception):
    """The input must not be sent; the caller records ``reason`` and continues."""

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(reason)
        self.reason = reason
        self.detail = detail


class CaptureFailed(Blocked):
    """The pre-click recapture failed. The caller decides whether to stop.

    ``cause`` keeps the original exception so a mode can still map its own
    capture codes (for example a WGC timeout) instead of a generic name.
    """

    def __init__(self, reason: str, detail: str = "", cause: Exception | None = None) -> None:
        super().__init__(reason, detail)
        self.cause = cause

    @property
    def stop_reason(self) -> str:
        return getattr(self.cause, "reason", None) or type(self.cause).__name__


class Rejected(Blocked):
    """The mode's own pre-click check refused this point.

    ``reason`` is the mode's own problem code (for example
    ``point_outside_game_controls``); the caller turns it into its rejected
    status instead of a transport or deadline reason.
    """

    @property
    def problem(self) -> str:
        return self.reason


def same_window(first, second) -> bool:
    """Same handle, process, title, client geometry and a foreground pre-click."""
    return (
        second.window.handle == first.window.handle
        and second.window.process_id == first.window.process_id
        and second.window.process == first.window.process
        and second.window.title == first.window.title
        and second.window.client_origin == first.window.client_origin
        and second.window.client_size == first.window.client_size
        and second.size == second.window.client_size
        and bool(second.window.foreground)
    )


def send_deadline(captured, ttl, hard_deadline=None) -> float:
    """The last instant an input for this capture may go out."""
    expires_at = captured.captured_at + float(ttl)
    if hard_deadline is not None:
        expires_at = min(expires_at, hard_deadline)
    return expires_at


def require_sendable(clock, captured, expires_at, *, reasons=None) -> None:
    """Foreground and frame-age checks that come before any recapture."""
    reasons = reasons or {}
    if not captured.window.foreground:
        raise Blocked(
            reasons.get("foreground", "window_not_foreground"),
            "the target window is not foreground",
        )
    now = clock.monotonic()
    if now < captured.captured_at or now >= expires_at:
        raise Blocked(
            reasons.get("expired", "frame_expired"),
            "the decision capture is outside the permitted time",
        )


def build_request(captured, point, expires_at) -> ClickRequest:
    """Build one click request. Raises ``ValueError`` for an unusable point.

    Callers that need to tell "the request was never built" apart from "the
    send failed" build here and send separately; ``guarded_input`` collapses
    both into one uncertain receipt.
    """
    window = captured.window
    return ClickRequest(
        handle=window.handle,
        process_id=window.process_id,
        process=window.process,
        client_origin=window.client_origin,
        client_size=window.client_size,
        image_point=(int(point[0]), int(point[1])),
        expires_at=expires_at,
    )


def send_request(clicker, request, *, action="left_click", reasons=None) -> ClickReceipt:
    """Send one already-built request; a backend exception is one uncertain receipt."""
    reasons = reasons or {}
    try:
        if action == "hover":
            return clicker.move_cursor(request)
        if action == "right_click":
            return clicker.right_click(request)
        if action == "ctrl_left_click":
            return clicker.ctrl_left_click(request)
        return clicker.left_click(request)
    except Exception as error:  # a backend bug must not look like "sent"
        return ClickReceipt(
            "uncertain",
            code=reasons.get("input_error", "input_exception"),
            detail=f"{type(error).__name__}: {error}",
        )


def send_key(clicker, captured, key, expires_at, *, reasons=None) -> ClickReceipt:
    """Send one hotkey; the cursor never moves."""
    reasons = reasons or {}
    try:
        return clicker.press_key(captured.window, key, expires_at=expires_at)
    except Exception as error:
        return ClickReceipt(
            "uncertain",
            code=reasons.get("input_error", "input_exception"),
            detail=f"{type(error).__name__}: {error}",
        )


def send_click(clicker, captured, point, expires_at, *, action="left_click", reasons=None):
    """Build and send in one fail-closed step, for callers that need no split."""
    reasons = reasons or {}
    try:
        request = build_request(captured, point, expires_at)
    except Exception as error:
        return ClickReceipt(
            "uncertain",
            code=reasons.get("input_error", "input_exception"),
            detail=f"{type(error).__name__}: {error}",
        )
    return send_request(clicker, request, action=action, reasons=reasons)


def _send(clicker, captured, expires_at, action, point, key, reasons) -> ClickReceipt:
    if action == "press_key":
        return send_key(clicker, captured, key, expires_at, reasons=reasons)
    return send_click(clicker, captured, point, expires_at, action=action, reasons=reasons)


def guarded_input(
    *,
    clock,
    captured,
    expires_at,
    recapture,
    clicker,
    action,
    point=None,
    key=None,
    validate=None,
    resolve_point=None,
    before_send=None,
    reasons=None,
):
    """Run the ladder, then send once. Returns ``(receipt, pre_capture)``.

    ``recapture`` is called with ``handle``, ``foreground_timeout_seconds=0``
    and the remaining time, and returns the same six-tuple the modes already
    use. ``validate(pre_capture, pre_image)`` returns ``None`` to accept or a
    ``(reason, detail)`` pair to block; it runs on the pre-click frame, before
    the deadline is checked one last time. ``resolve_point``, when supplied,
    can update a click point from that same frame or raise ``Rejected``.
    ``before_send()`` runs once the
    input is certain to be attempted, so a mode can persist its pending state
    after every check and before the backend can touch the mouse.
    """
    reasons = reasons or {}
    require_sendable(clock, captured, expires_at, reasons=reasons)
    remaining = expires_at - clock.monotonic()
    try:
        _, pre_image, _, _, _, pre = recapture(
            handle=captured.window.handle,
            foreground_timeout_seconds=0.0,
            capture_timeout_seconds=remaining,
        )
    except Exception as error:
        raise CaptureFailed(
            reasons.get("capture_failed", "pre_click_capture_failed"),
            f"{type(error).__name__}: {error}",
            cause=error,
        ) from error
    if not same_window(captured, pre):
        raise Blocked(
            reasons.get("window_changed", "pre_click_window_changed"),
            "the pre-click capture is not the same foreground client window",
        )
    if pre.captured_at < captured.captured_at:
        raise Blocked(
            reasons.get("expired", "frame_expired"),
            "the pre-click capture is older than the decision capture",
        )
    if clock.monotonic() >= expires_at:
        raise Blocked(
            reasons.get("expired", "frame_expired"),
            "the deadline was reached during the pre-click capture",
        )
    if resolve_point is not None:
        point = resolve_point(pre, pre_image)
    if validate is not None:
        problem = validate(pre, pre_image)
        if problem:
            raise Rejected(*problem)
    if clock.monotonic() >= expires_at:
        raise Blocked(
            reasons.get("expired", "frame_expired"),
            "the deadline was reached before the input was sent",
        )
    if before_send is not None:
        before_send()
    return _send(clicker, pre if resolve_point is not None else captured, expires_at, action, point, key, reasons), pre
