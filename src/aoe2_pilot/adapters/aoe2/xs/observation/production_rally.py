"""Observe the game's rally setting and evidence from later recruits."""

from math import dist

from ..actions.rally import production_building
from ..actions.unit_orders import ARRIVAL_RADIUS
from ..bridge.xs_bridge import LABELS, MILITARY_UNITS, STOCK_BY_SOURCE
from .unit_birth import nearby_producer


def production_rallies(snapshot, samples=(), commands=(), *, production=None):
    orders = {order["target"]: order for order in commands
              if order["action"] == "set_rally" and order["game_s"] <= snapshot.game_s}
    pending = {row["id"]: row["accepted_pending_birth_at_least"]
               for row in (production or {}).get("centers", ())}
    rallies = []
    for ident, point in sorted(snapshot.rally_points.items()):
        building = snapshot.entities.get(ident, {})
        if not production_building(building):
            continue
        kind = building["kind"]
        row = dict(id=ident, tag=f"{LABELS[kind]}{ident}", kind=kind, game_readback=point)
        order = orders.get(ident)
        if kind == "town_center":
            row["new_villager_assignment"] = villager_rally_assignment(snapshot, point, order)
            if production is not None:
                row["accepted_pending_birth_at_least"] = pending.get(ident)
        if order is not None:
            evidence = rally_evidence(order, snapshot, samples, commands)
            row["last_setting_state"] = evidence["state"]
            if recruits := evidence.get("new_units_at_rally"):
                row.update(new_units_at_rally=recruits[-3:], confirmed_recruit_count=len(recruits))
        rallies.append(row)
    return rallies


def villager_rally_assignment(snapshot, point, order):
    if point is None:
        return dict(action="await_assignment")
    if point[2] in (-1, 0):
        return dict(action="move", point=list(point[:2]))
    target = int(point[2])
    kind = snapshot.entities.get(target, {}).get("kind")
    stock = STOCK_BY_SOURCE.get(kind)
    if stock is None and order is not None and matches_rally(point, order):
        kind, stock = order.get("resource"), order.get("rally_resource")
    if stock is None:
        return dict(action="unknown", target=target)
    tag = f"{LABELS[kind]}{target}" if kind in LABELS else target
    return dict(action="gather", resource=stock, target=tag)


def matches_rally(point, order):
    if point is None:
        return False
    if "rally_target" in order:
        return point[2] == order["rally_target"]
    return point[2] in (-1, 0) and dist(point[:2], order["point"]) < 0.05


def recruits_at_rally(order, snapshot, history, commands):
    """Use a new ID near one plausible producer and its later position or work target."""
    building = order["target"]
    kind = order["production_kind"]
    villagers = kind == "town_center"
    edited_workers = {actor for command in commands if command["game_s"] > order["game_s"]
                      for actor in command.get("actors", ())}
    living = snapshot.records("worker") if villagers else snapshot.military
    seen = set()
    confirmed = []
    previous = None
    for sample in history:
        if sample.game_s > snapshot.game_s:
            break
        units = sample.records("worker") if villagers else sample.military
        born = units.keys() - seen
        seen.update(units)
        if (sample.game_s > order["game_s"] and previous is not None
                and 0 < sample.game_s - previous.game_s <= 2
                and (not villagers or sample.created - previous.created == len(born))):
            for ident in sorted(born & living.keys() - edited_workers):
                unit = units[ident]
                producer_kind = "town_center" if villagers else MILITARY_UNITS[unit["unit"]][1]
                if producer_kind != kind:
                    continue
                if nearby_producer(sample, unit["position"], producer_kind) != building:
                    continue
                active = living[ident]
                if "rally_target" in order:
                    matches = order["rally_target"] in (active.get("target"), active.get("secondary_target"))
                    state = "carrying_resource" if active.get(order.get("rally_resource"), 0) > 0 else "target_observed"
                else:
                    matches = dist(active["position"][:2], order["point"]) <= ARRIVAL_RADIUS
                    state = "arrived"
                if matches:
                    confirmed.append(dict(id=ident, first_seen_game_s=sample.game_s, state=state))
        previous = sample
    return confirmed


def rally_evidence(order, snapshot, samples, commands):
    ident = order["target"]
    sequence = order.get("sequence", 0)
    if any(other["action"] == "set_rally" and other["target"] == ident and other.get("sequence", 0) > sequence
           and other["game_s"] <= snapshot.game_s for other in commands):
        return dict(state="rally_replaced")
    history = [sample for sample in samples if sample.game_s < snapshot.game_s]
    history.append(snapshot)
    reading = next((sample for sample in reversed(history)
                    if sample.game_s > order["game_s"] and ident in sample.rally_points), None)
    if reading is None or not production_building(snapshot.entities.get(ident, {})):
        return dict(state="rally_setting_unconfirmed")
    point = reading.rally_points[ident]
    matches = matches_rally(point, order)
    result = dict(state="rally_setting_observed" if matches else "rally_setting_differs", game_readback=point,
                  readback_game_s=reading.game_s)
    if matches:
        result["new_units_at_rally"] = recruits_at_rally(order, snapshot, history, commands)
    return result
