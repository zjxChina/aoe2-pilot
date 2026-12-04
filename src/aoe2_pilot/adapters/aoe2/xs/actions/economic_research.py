"""Offer and validate optional economic research on the native game queues."""

from ..bridge.xs_bridge import ECONOMIC_TECHS, LABELS, TECH_STATES, command_verb
from ..trials.build_evidence import complete
from .action_feedback import ActionCheckError


QUEUE_ACTIONS = {"train", "train_military", "research_feudal", "research_castle", "research"}


def research_state(snapshot, technology):
    return TECH_STATES.get(snapshot.economic_techs.get(technology, {}).get("state"), "unknown")


def research_building(technology, entity):
    kind = entity.get("kind")
    return kind == ECONOMIC_TECHS[technology][1] and (kind == "town_center" or complete(entity))


def missing_research_resources(snapshot, cost):
    stock = dict(food=snapshot.food, wood=snapshot.wood, **snapshot.minerals)
    return {resource: required for resource, required in cost.items()
            if required > 0 and stock.get(resource, 0) < required}


def economic_research_options(snapshot, commands):
    options = {}
    for technology, info in snapshot.economic_techs.items():
        state = research_state(snapshot, technology)
        if state == "ready" and info.get("cost") is not None:
            buildings = [f"{LABELS[entity['kind']]}{ident}" for ident, entity in snapshot.entities.items()
                         if research_building(technology, entity)]
            if buildings:
                cost = {resource: amount for resource, amount in info["cost"].items() if amount > 0}
                options[technology] = dict(state=state, targets=buildings, cost=cost,
                                           affordable=not missing_research_resources(snapshot, cost), seconds=info["seconds"])
        elif state in ("queued", "researching"):
            order = next((row for row in reversed(commands) if row["action"] == "research"
                          and row["technology"] == technology and row["game_s"] <= snapshot.game_s), None)
            options[technology] = dict(state=state, **({"target": order["target"]} if order else {}))
    return options


def validate_economic_research(decision, snapshot):
    technology = decision["technology"]
    if not research_building(technology, snapshot.entities.get(decision["target"], {})):
        raise ActionCheckError("research_building_unavailable", "指定研发建筑已不可用或尚未完工。")
    state = research_state(snapshot, technology)
    if state != "ready":
        raise ActionCheckError("research_not_ready", f"本局科技 {technology} 当前状态为 {state}。", details={"tech_state": state})
    cost = snapshot.economic_techs[technology]["cost"]
    if cost is None:
        raise ActionCheckError("research_cost_unknown", "当前观察缺少这项科技的本局费用，请等待新的游戏状态。")
    if missing := missing_research_resources(snapshot, cost):
        raise ActionCheckError("insufficient_research_resources", "当前资源不足以研究该科技。", details={"unaffordable": missing})
    decision["research_cost"] = {resource: amount for resource, amount in cost.items() if amount > 0}
    return command_verb("research")
