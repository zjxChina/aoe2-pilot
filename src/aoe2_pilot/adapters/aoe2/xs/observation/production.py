"""Report villager orders and the population room available for births."""

from bisect import bisect_left
import json

from ..bridge.xs_bridge import LABELS
from ..trials.build_evidence import unfinished_building


PRODUCTION_SUMMARY_HEADING = "生产摘要"
TRAINING_QUEUE_GUIDE = (
    "出村前一起看在场村民、已受理待出生的下界、空余人口和食物开销。"
    "待出生只在实际出生后计入任务进度；null 表示缺少队列证据。"
    "pending_birth_room_shortfall_at_least 是已受理待出生人数下界超出当前空位的数量。"
    "houses_under_construction 给出住房施工点数，新增空位以完工后的游戏读数为准。"
)


def villager_tasks_covered(training_progress):
    return bool(training_progress) and all(counts["remaining_after_accepted_orders"] == 0
                                           for counts in training_progress.values())


def planned_birth_room(production, task_training, villager_target):
    """Project room from observed capacity and the largest applicable villager target."""
    if not task_training and villager_target is None:
        return ""
    pending = production["accepted_pending_birth_at_least"]
    task_orders = [counts["remaining_after_accepted_orders"] for counts in task_training]
    plan = "额外出村计划未声明。" if villager_target is None else f"计划达到 {villager_target} 名在场村民。"
    if pending is None or None in task_orders:
        return plan + "待出生队列或任务余单尚待核对，出生后的空位未确认。"
    task_remaining = max(task_orders, default=0)
    extra_orders = 0
    if villager_target is not None:
        villagers_after_task = production["villagers_alive"] + pending + task_remaining
        extra_orders = max(0, villager_target - villagers_after_task)
        plan += f"按已知安排估算，还计划额外排 {extra_orders} 单。"
    room = production["capacity"] - production["population"] - pending - task_remaining - extra_orders
    room_text = f"至多还剩 {room} 个空位" if room >= 0 else f"至少还缺 {-room} 个空位"
    return plan + f"按当前人口上限，已排及上述待排村民都出生后，{room_text}。"


def villager_task_orders(counts):
    task = f"村民任务目标 {counts['target']} 名，"
    remaining = counts["remaining_after_accepted_orders"]
    if remaining is None:
        return task + "还需排几单待核对。"
    return task + f"按已受理队列还需为任务排 {remaining} 单。"


def housing_progress_summary(production):
    progress = [(f"{house['tag']} 施工 {house['build_points']:g}/{house['required_points']:g}"
                 if house["build_points"] is not None else f"{house['tag']} 正在施工，进度未读到")
                for house in production.get("houses_under_construction", ())]
    if awaiting := production.get("houses_pending_foundation"):
        progress.append(f"{awaiting} 座住房已下令，地基待确认")
    if progress:
        return f"住房进度 {'，'.join(progress)}。"
    housing = "住房施工 0 座。"
    if (cost := production.get("house_wood_cost")) is not None and (wood := production.get("wood")) is not None:
        housing += f"现有 {wood:g} 木材，建一座房需 {cost:g} 木材。"
    return housing


def population_room_after_pending_births(production):
    """Estimate the maximum free room after births covered by accepted orders."""
    room = production["population_room"]
    pending = production["accepted_pending_birth_at_least"]
    if room == 0:
        return 0
    if pending is None:
        return None
    remaining = max(0, room - pending)
    if remaining and production.get("centers_with_unknown_pending"):
        return None
    return remaining


def production_summary(production, *, task_training=(), planned_villager_target=None, rally_context=None):
    """Show population room, incoming villagers and their work options together."""
    room = production["population_room"]
    pending = production["accepted_pending_birth_at_least"]
    queue = "待出生人数未确认" if pending is None else f"已受理待出生至少 {pending} 名"
    summary = f"人口 {production['population']}/{production['capacity']}，当前空位 {room}。{queue}。"
    lines = [PRODUCTION_SUMMARY_HEADING, summary]
    lines.extend(villager_task_orders(counts) for counts in task_training)
    if projection := planned_birth_room(production, task_training, planned_villager_target):
        lines.append(projection)
    elif pending is not None:
        if shortfall := production["pending_birth_room_shortfall_at_least"]:
            lines.append(f"已受理订单至少还缺 {shortfall} 个空位。")
        elif room:
            after_births = population_room_after_pending_births(production)
            if after_births == 0:
                lines.append("已排村民出生后会用完当前空位。")
            elif after_births is None:
                lines.append("待出生队列还有未核对部分，出生后的空位未确认。")
            else:
                lines.append(f"扣除已确认待出生人数后，至多还剩 {after_births} 个空位。")
    if not room:
        lines.append("当前人口已满，继续训练需要空位。")
    if not room or (pending is not None and pending >= room):
        lines.append(housing_progress_summary(production))
    if rally_context:
        lines.append(json.dumps(rally_context, ensure_ascii=False, separators=(",", ":")))
    return "\n".join(lines) + "\n"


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
        births = order.get("player_villagers_created_at_receipt")
        if births is None:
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
        native_queue = snapshot.entities[center["id"]].get("villager_queue_count")
        if native_queue is not None:
            center["observed_villager_queue"] = native_queue
        pending_count = (native_queue if native_queue is not None or snapshot.backend == "aoe2control"
                         else pending_villager_births(snapshot, samples, changes))
        center.update(accepted_pending_birth_at_least=pending_count,
                      last_training_game_s=latest.get("game_s"),
                      player_births_since_last_training_receipt=births_since_receipt)
    counts = [center["accepted_pending_birth_at_least"] for center in production["centers"]]
    known = [count for count in counts if count is not None]
    pending = snapshot.queued_units.get("villager") if snapshot.backend == "aoe2control" else (
        sum(known) if known or not counts else None)
    # Older Bridge journals may only have the single-center count.
    if pending is None and snapshot.backend == "aoe2control" and len(counts) == 1:
        pending = counts[0]
    room = production["population_room"]
    houses = [
        dict(tag=f"{LABELS['house']}{ident}", build_points=house["build_points"],
             required_points=house["required_points"])
        for ident, house in sorted(snapshot.records("house").items())
        if unfinished_building(house)
    ]
    production.update(wood=snapshot.wood, house_wood_cost=snapshot.building_cost("house"),
                      accepted_pending_birth_at_least=pending,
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
