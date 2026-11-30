"""Enable the original game's Auto Scout command and verify it through XS."""

import time

from aoe2_pilot.adapters.aoe2.action_gate import Blocked, guarded_input
from .scout_panel import AUTO_SCOUT_CLIENT_SIZES, auto_scout_button_point

from ..bridge.xs_bridge import auto_scouting
from ..observation.game_observation import map_point_visible, view_point


# The 1080p layout has a wider viewport but keeps the calibrated map tile scale at the same zoom.
SCOUT_PROJECTION_WIDTH = {(1920, 1080): 1616}


def enable_auto_scout(collector, target, captured, *, clock, deadline, recapture, clicker):
    def latest_scout():
        snapshot = collector.samples()[-1]
        scout = snapshot.records("scout").get(target)
        if scout is None:
            raise Blocked("scout_unavailable")
        return snapshot, scout

    def scout_point(_, image):
        snapshot, scout = latest_scout()
        if auto_scouting(scout):
            raise Blocked("already_active")
        if image.size not in AUTO_SCOUT_CLIENT_SIZES:
            raise Blocked("scout_panel_layout_unsupported")
        projection_width = SCOUT_PROJECTION_WIDTH.get(image.size)
        if not map_point_visible(scout["position"][:2], snapshot, image.size, projection_width=projection_width):
            raise Blocked("scout_off_screen")
        x, feet_y = view_point(scout["position"], snapshot.camera, snapshot.zoom, image.size,
                               projection_width=projection_width)
        return x, feet_y - round(17 * snapshot.zoom)

    def command_point(_, image):
        _, scout = latest_scout()
        if auto_scouting(scout):
            raise Blocked("already_active")
        point = auto_scout_button_point(image)
        if point is None:
            raise Blocked("auto_scout_button_unconfirmed")
        return point

    def click(frame, resolve_point):
        return guarded_input(clock=clock, captured=frame, expires_at=expires_at, recapture=recapture,
                             clicker=clicker, action="left_click", resolve_point=resolve_point)

    expires_at = min(deadline, clock.monotonic() + 5)
    stage = "select"
    try:
        receipt, selected = click(captured, scout_point)
        if receipt.status != "sent":
            return dict(status="not_sent", stage=stage, reason=receipt.code)
        stage = "activate"
        time.sleep(min(0.15, max(0, expires_at - clock.monotonic())))
        receipt, _ = click(selected, command_point)
    except Blocked as error:
        status = "already_active" if error.reason == "already_active" else "not_sent"
        return dict(status=status, stage=stage, reason=error.reason)
    if receipt.status == "rejected":
        return dict(status="not_sent", stage=stage, reason=receipt.code)
    if receipt.status == "uncertain":
        return dict(status="sent_unconfirmed", stage=stage, reason=receipt.code)
    try:
        def scout_active(snapshot):
            scout = snapshot.records("scout").get(target)
            return scout is not None and auto_scouting(scout)

        observed = collector.wait(scout_active, timeout=max(0, min(3, deadline - clock.monotonic())))
    except (TimeoutError, RuntimeError):
        return dict(status="sent_unconfirmed", stage="verify", reason="auto_scout_state_unconfirmed")
    scout = observed.records("scout")[target]
    return dict(status="confirmed", stage="verify", game_s=observed.game_s,
                action_code=scout["action"], order_code=scout["order"])
