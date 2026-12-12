"""Link an order to its receipt observation and bounded follow-up evidence."""

from ..actions.production_orders import training_item


RECEIPT_EFFECT_GAME_S = 4
MAX_SAMPLE_GAP_GAME_S = 2


def receipt_indices(samples):
    indices = {}
    for index, sample in enumerate(samples):
        receipt = sample.receipt
        if receipt and all(field in receipt for field in ("sequence", "code", "target")):
            key = (receipt["sequence"], receipt["code"], receipt["target"])
            indices.setdefault(key, index)
    return indices


def unchanged_training_queue(order, sample):
    """Use the matched receipt as a starting point if its training queue is unchanged."""
    if order["action"] not in ("train", "train_military"):
        return False
    queue = (sample.receipt or {}).get("training_queue") or {}
    item = training_item(order)
    opening = queue.get("pending_before")
    readback = queue.get("pending_after")
    current = sample.queued_units.get(item, readback)
    return (queue.get("item") == item and type(opening) is int and opening >= 0
            and current == opening and readback in (None, opening))


def effect_window(samples, receipt_index, order, *, stop_before_s=None, from_receipt=False):
    """Bound effect evidence to adjacent samples before the next relevant order."""
    receipt = samples[receipt_index]
    command_game_s = order["game_s"]
    if receipt.game_s < command_game_s:
        return ()
    if from_receipt:
        if not unchanged_training_queue(order, receipt):
            return ()
        before_index = receipt_index
    else:
        before_index = receipt_index - 1
        while before_index >= 0 and samples[before_index].game_s > command_game_s:
            before_index -= 1
        if before_index < 0 or command_game_s - samples[before_index].game_s > MAX_SAMPLE_GAP_GAME_S:
            return ()
    last = receipt.game_s + RECEIPT_EFFECT_GAME_S
    if stop_before_s is not None:
        last = min(last, stop_before_s - 1)
    if last < receipt.game_s:
        return ()
    end = before_index + 1
    while end < len(samples) and samples[end].game_s <= last:
        if samples[end].game_s - samples[end - 1].game_s > MAX_SAMPLE_GAP_GAME_S:
            break
        end += 1
    return samples[before_index:end] if end > receipt_index else ()


def observed_training_additions(order, before, after, receipt):
    """Read the increase in this unit's queue, limited by the requested addition."""
    item = training_item(order)
    queue = receipt.get("training_queue") or {}
    if queue.get("item", item) != item:
        return None
    opening = queue.get("pending_before")
    if opening is None:
        opening = before.queued_units.get(item)
    current = after.queued_units.get(item)
    if current is None and after.receipt is receipt:
        current = queue.get("pending_after")
    if opening is None or current is None:
        return None
    change = current - opening
    maximum = order["queue_total"] - opening if "queue_total" in order else 1
    return change if 0 < change <= maximum else None
