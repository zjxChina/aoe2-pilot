"""Expose legal production items and observed queue evidence by producer."""

from ..actions.production_orders import MAX_TRAIN_QUEUE, MAX_XS_TRAIN_COUNT, production_order
from ..bridge.xs_bridge import ECONOMIC_TECHS, LABELS, MILITARY_UNITS, TECH_STATES
from ..trials.build_evidence import complete


RESEARCH_BUILDINGS = {building for _, building in ECONOMIC_TECHS.values()}


def production_queues(snapshot, production, research_options, commands, *, age_items=()):
    centers = {entry["id"]: entry for entry in production["centers"]}
    queues = {}
    for ident, building in snapshot.entities.items():
        kind = building["kind"]
        tag = f"{LABELS[kind]}{ident}"
        if ident not in centers and not complete(building):
            continue
        train = (["villager"] if ident in centers else
                 [unit for unit, option in snapshot.military_options.items()
                  if option["available"] and MILITARY_UNITS[unit][1] == kind])
        research = {tech: info["state"] for tech, info in research_options.items()
                    if tag in info.get("targets", ()) or info.get("target") == ident}
        if ident in centers:
            for age in age_items:
                state = TECH_STATES.get(getattr(snapshot, f"{age}_state"), "unknown")
                if state in ("ready", "queued", "researching"):
                    # The technology state is player-wide. Link its active queue only with a known request.
                    request = next((order for order in reversed(commands) if order["action"] == f"research_{age}"
                                    and order["game_s"] <= snapshot.game_s), None)
                    if state == "ready" or request and request["target"] == ident:
                        research[age] = state
        if not (train or research or kind in RESEARCH_BUILDINGS):
            continue
        queue = dict(target=tag, train=train, research=research)
        if ident in centers:
            queue["villagers_pending_at_least"] = centers[ident]["accepted_pending_birth_at_least"]
            if snapshot.backend == "xs":
                queue["villager_train_count"] = {"maximum_per_request": MAX_XS_TRAIN_COUNT}
            if production.get("cancel_villager_target") == ident:
                queue["cancel"] = ["villager"]
        elif train:
            queue["train_costs"] = {unit: {stock: count for stock, count in snapshot.military_options[unit].get("cost", {}).items()
                                                 if count > 0} for unit in train}
        if train and snapshot.backend == "aoe2control":
            queue["train_queue_total"] = {"pending_by_item_player_wide": {unit: snapshot.queued_units.get(unit) for unit in train},
                                          "maximum_target": MAX_TRAIN_QUEUE}
        queues[ident] = queue

    recent = {}
    for order in reversed(commands):
        ident = order.get("target")
        if ident in queues and ident not in recent and order["game_s"] <= snapshot.game_s:
            if entry := production_order(order):
                recent[ident] = dict(operation=entry["operation"], item=entry["item"], game_s=order["game_s"])
                if "queue_total" in entry:
                    recent[ident]["queue_total"] = entry["queue_total"]
    for ident, entry in recent.items():
        queues[ident]["last_accepted_request"] = entry
    return list(queues.values())
