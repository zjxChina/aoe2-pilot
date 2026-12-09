"""Ground a single villager cancellation in the native global queue."""

from PIL import Image

from aoe2_pilot.adapters.aoe2.action_gate import Blocked, guarded_input, same_window


QUEUE_CLIENT_SIZE = (1616, 909)
REFERENCE_SIZE = (1200, 675)
# Both villager portraits and different training progress overlays, from the blue player's queue.
VILLAGER_ICON_HASHES = (
    0x1F1C1E1A1A636666, 0x3E3E474B0B99BDBD, 0x3D3E474B2B198D9D, 0x1D1E474B2B199D9D,
    0x9E9D9F9B1A636766, 0x9E9C9A999B636767, 0x9F9D9F9B9A636666, 0xB9BEC78B0B099DBD,
    0xB9BEE78B0B199DBD, 0x9DBEC78B2B199D9D, 0x9E9C9E9A9A636666, 0x1E1C1E1B5A736676,
)


def villager_queue_point(image):
    if image.size != QUEUE_CLIENT_SIZE:
        return None
    scaled = image.resize(REFERENCE_SIZE, Image.Resampling.BICUBIC)
    crop = scaled.crop((5, 38, 22, 56)).convert("L").resize((9, 8), Image.Resampling.LANCZOS)
    pixels = list(crop.getdata())
    signature = 0
    for row in range(8):
        for col in range(8):
            index = row * 9 + col
            signature = (signature << 1) | (pixels[index] > pixels[index + 1])
    if min((signature ^ reference).bit_count() for reference in VILLAGER_ICON_HASHES) > 6:
        return None
    return (16, 64)


def cancellation_target(image, production):
    centers = production["centers"]
    if len(centers) == 1 and centers[0]["accepted_pending_birth_at_least"] == 1:
        if centers[0].get("observed_villager_queue") == 1 or villager_queue_point(image) is not None:
            return centers[0]["id"]
    return None


def cancel_villager(collector, target, observed, captured, *, clock, deadline, recapture, clicker):
    """Send once, then look for a refund and disappearance without a birth."""
    before = None

    def locate(_, image):
        nonlocal before
        before = collector.samples()[-1]
        if set(before.records("town_center")) != {target} or before.created != observed.created:
            raise Blocked("queue_changed")
        point = villager_queue_point(image)
        if point is None:
            raise Blocked("villager_queue_unconfirmed")
        return point

    def result(status, reason, **extra):
        return dict(status=status, reason=reason, **extra)

    expires_at = min(deadline, clock.monotonic() + 5)
    try:
        receipt, _ = guarded_input(clock=clock, captured=captured, expires_at=expires_at, recapture=recapture,
                                   clicker=clicker, action="ctrl_left_click", resolve_point=locate)
    except Blocked as error:
        return result("not_sent", error.reason)
    if receipt.status == "rejected":
        return result("not_sent", receipt.code)
    if receipt.status == "uncertain":
        return result("sent_unconfirmed", receipt.code, delivery="unknown")
    try:
        after = collector.wait(lambda sample: sample.game_s > before.game_s,
                               timeout=max(0, min(3, deadline - clock.monotonic())))
        _, image, _, _, _, new_capture = recapture(
            handle=captured.window.handle, foreground_timeout_seconds=0,
            capture_timeout_seconds=max(0, min(3, deadline - clock.monotonic())),
        )
    except Exception:
        return result("sent_unconfirmed", "no_followup_observation", delivery="sent")
    if (same_window(captured, new_capture) and after.created == before.created
            and after.food - before.food >= before.training_food and villager_queue_point(image) is None):
        return result("confirmed", "queue_item_removed", game_s=after.game_s)
    return result("sent_unconfirmed", "cancellation_unconfirmed", delivery="sent")
