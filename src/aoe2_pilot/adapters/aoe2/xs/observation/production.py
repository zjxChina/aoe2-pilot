"""Estimate unresolved villager orders from receipts and observed births."""

from bisect import bisect_left


def pending_villager_births(snapshot, samples, training):
    """Count accepted orders not yet accounted for by player-wide births."""
    if not training:
        return 0
    history = [sample for sample in samples if sample.game_s < snapshot.game_s]
    seconds = [sample.game_s for sample in history]
    previous_births = None
    pending = 0
    for order in training:
        index = bisect_left(seconds, order["game_s"]) - 1
        if index < 0:
            return None
        births = history[index].created
        if not 0 <= births <= snapshot.created or previous_births is not None and births < previous_births:
            return None
        if previous_births is not None:
            pending = max(0, pending - (births - previous_births))
        pending += 1
        previous_births = births
    return max(0, pending - (snapshot.created - previous_births))


def town_center_production(snapshot, samples, commands):
    centers = []
    for ident in snapshot.records("town_center"):
        training = [order for order in commands if order["action"] == "train" and order.get("code") == 2
                    and order["target"] == ident and order["game_s"] <= snapshot.game_s]
        centers.append(dict(id=ident, accepted_pending_birth_at_least=pending_villager_births(snapshot, samples, training),
                            last_training_game_s=training[-1]["game_s"] if training else None))
    return dict(population_room=max(0, snapshot.cap - snapshot.population),
                villager_food_cost=snapshot.training_food, centers=centers)
