"""Report villager orders and the population room available for births."""

from bisect import bisect_left

from ..bridge.xs_bridge import LABELS
from ..trials.build_evidence import unfinished_building


TRAINING_QUEUE_GUIDE = (
    "出村前一起看在场村民、已受理待出生的下界、空余人口和食物开销。"
    "待出生只在实际出生后计入任务进度；null 表示缺少队列证据。"
    "pending_birth_room_shortfall_at_least 是已受理待出生人数下界超出当前空位的数量。"
    "houses_under_construction 给出住房施工点数，新增空位以完工后的游戏读数为准。"
)


def town_center_targets(entities):
    return [dict(id=ident, tag=f"{LABELS['town_center']}{ident}") for ident, entity in entities.items()
            if entity["kind"] == "town_center"]


def training_conditions(snapshot):
    room = max(0, snapshot.cap - snapshot.population)
    blockers = []
    if room == 0:
        blockers.append("population_full")
    if snapshot.food < snapshot.training_food:
        blockers.append("insufficient_food")
    return dict(food=snapshot.food, villager_food_cost=snapshot.training_food, population=snapshot.population,
                capacity=snapshot.cap, population_room=room, preflight_blockers=blockers)


def training_observation(snapshot):
    return dict(training_conditions(snapshot), centers=town_center_targets(snapshot.entities),
                villagers_alive=len(snapshot.records("worker")), player_villagers_created=snapshot.created)


def training_intent(answer):
    """Retain the model's reason without inferring an occupation from it."""
    reason = answer.get("reason")
    return reason.strip()[:200] if isinstance(reason, str) and reason.strip() else None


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
        pending = max(0, pending + (-1 if order["action"] == "cancel_villager" else 1))
        previous_births = births
    return max(0, pending - (snapshot.created - previous_births))


def town_center_production(snapshot, samples, commands):
    production = training_observation(snapshot)
    for center in production["centers"]:
        training = [order for order in commands if order["action"] == "train" and order.get("code") == 2
                    and order["target"] == center["id"] and order["game_s"] <= snapshot.game_s]
        latest = training[-1] if training else {}
        created_at_receipt = latest.get("player_villagers_created_at_receipt")
        births_since_receipt = None
        if created_at_receipt is not None and 0 <= created_at_receipt <= snapshot.created:
            births_since_receipt = snapshot.created - created_at_receipt
        changes = [order for order in commands if order["target"] == center["id"]
                   and order["game_s"] <= snapshot.game_s
                   and (order["action"] == "cancel_villager"
                        or (order["action"] == "train" and order.get("code") == 2))]
        center.update(accepted_pending_birth_at_least=pending_villager_births(snapshot, samples, changes),
                      last_training_game_s=latest.get("game_s"),
                      player_births_since_last_training_receipt=births_since_receipt)
    counts = [center["accepted_pending_birth_at_least"] for center in production["centers"]]
    known = [count for count in counts if count is not None]
    pending = sum(known) if known or not counts else None
    room = production["population_room"]
    houses = [
        dict(tag=f"{LABELS['house']}{ident}", build_points=house["build_points"],
             required_points=house["required_points"])
        for ident, house in sorted(snapshot.records("house").items())
        if unfinished_building(house)
    ]
    production.update(accepted_pending_birth_at_least=pending,
                      pending_birth_room_shortfall_at_least=max(0, pending - room) if pending is not None else None,
                      houses_under_construction=houses,
                      villagers_with_accepted_orders_at_least=(production["villagers_alive"] + pending
                                                               if pending is not None else None),
                      centers_with_unknown_pending=[center["id"] for center in production["centers"]
                                                    if center["accepted_pending_birth_at_least"] is None])
    intentions = []
    for order in reversed(commands):
        if (order["action"] != "train" or order.get("code") != 2
                or order["game_s"] > snapshot.game_s or not order.get("training_intent")):
            continue
        created = order.get("player_villagers_created_at_receipt")
        births = snapshot.created - created if created is not None and 0 <= created <= snapshot.created else None
        intentions.append(dict(game_s=order["game_s"], town_center=order["target"], reason=order["training_intent"],
                               player_births_since_receipt=births))
        if len(intentions) == 3:
            break
    if intentions:
        production["recent_training_intents"] = intentions
    return production
