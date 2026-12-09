"""Verify that a model-issued build became a working resource drop-off."""

from math import dist

from ..bridge.xs_bridge import BUILDINGS, FEUDAL_BUILDINGS, constructing


STOCKS = {"wood": "wood", "berries": "food", "livestock": "food", "hunt": "food", "gold": "gold", "stone": "stone"}
DROP_OFFS = {"wood": {"town_center", "lumber_camp"}, "food": {"town_center", "mill"},
             "gold": {"town_center", "mining_camp"}, "stone": {"town_center", "mining_camp"}}


def stock(snapshot, resource):
    if resource in ("food", "wood"):
        return getattr(snapshot, resource)
    return snapshot.minerals.get(resource, 0)


def complete(unit):
    if "building_state" in unit:
        return unit["building_state"] == "completed"
    return (unit.get("required_points", 0) > 0 and unit.get("build_points", 0) >= unit["required_points"] - 0.01
            or unit.get("max_hit_points", 0) > 0 and unit.get("hit_points", 0) >= unit["max_hit_points"] - 0.01)


def unfinished_building(unit):
    if "building_state" in unit:
        return unit.get("kind") in FEUDAL_BUILDINGS and unit["building_state"] == "foundation"
    return (unit.get("kind") in FEUDAL_BUILDINGS and unit.get("required_points", 0) > 0
            and unit.get("build_points", -1) >= 0 and not complete(unit))


def construction_workers(snapshot):
    return {ident: worker["target"] for ident, worker in sorted(snapshot.records("worker").items())
            if worker["target"] >= 0 and constructing(worker)}


def available_dropoff(unit, resource):
    # The XS town-center sample does not carry the construction fields used for camps and mills.
    kind = unit.get("kind")
    return kind in DROP_OFFS[resource] and (kind == "town_center" or complete(unit))


def deposit(samples, building, resource, completed_at, *, worker_ids=None, source_ids=None, newest_first=False):
    return next(iter_deposits(samples, building, resource, completed_at, worker_ids=worker_ids,
                              source_ids=source_ids, newest_first=newest_first), None)


def iter_deposits(samples, building, resource, completed_at, *, worker_ids=None, source_ids=None,
                  newest_first=False, interval_indices=None):
    """Yield each worker's observed unloading event for this compatible building."""
    ident = building["id"]
    pairs = enumerate(zip(samples, samples[1:]))
    for index, (before, after) in reversed(list(pairs)) if newest_first else pairs:
        if interval_indices is not None and index not in interval_indices:
            continue
        increase = stock(after, resource) - stock(before, resource)
        if before.game_s < completed_at or after.game_s - before.game_s > 2 or increase <= 0:
            continue
        prior_building = before.entities.get(ident, {})
        current_building = after.entities.get(ident, {})
        if (prior_building.get("kind") != building["kind"] or current_building.get("kind") != building["kind"]
                or not available_dropoff(prior_building, resource) or not available_dropoff(current_building, resource)):
            continue
        point = current_building["position"][:2]
        destinations = {row["id"]: row["position"][:2] for row in before.entities.values()
                        if available_dropoff(row, resource)}
        alternatives = [position for dropoff, position in destinations.items() if dropoff != ident]
        other = min((dist(point, position) for position in alternatives), default=1000)
        for actor, old in before.records("worker").items():
            if worker_ids is not None and actor not in worker_ids:
                continue
            new = after.entities.get(actor)
            if not new or old.get(resource, 0) <= new.get(resource, 0):
                continue
            if source_ids is not None and not any(row.get(key) in source_ids for row in (old, new)
                                                  for key in ("target", "secondary_target")):
                continue
            distance = dist(point, new["position"][:2])
            if distance > 2.75 or increase < old[resource] - new.get(resource, 0):
                continue
            named = {row.get(key) for row in (old, new) for key in ("target", "secondary_target")} & destinations.keys()
            if named and named != {ident}:
                continue
            if not named and other < 6 and any(dist(position, new["position"][:2]) < distance + 2
                                               for position in alternatives):
                continue
            yield dict(building_id=ident, worker_id=actor, resource=resource, game_s=after.game_s,
                       carried_before=old[resource], carried_after=new.get(resource, 0),
                       stock_before=stock(before, resource), stock_after=stock(after, resource),
                       worker_position=new["position"], building_position=current_building["position"],
                       nearest_alternative=round(other, 2), target=new["target"],
                       secondary_target=new.get("secondary_target"))


def dropoff_delivery(samples, building, order, completed_at):
    grounding = order.get("site_grounding", {})
    resource = grounding.get("stock") or STOCKS.get(order.get("resource"))
    if resource is None:
        resource = {"mill": "food", "lumber_camp": "wood"}.get(building["kind"])
    if resource is None:
        return None
    source_ids = grounding.get("source_ids")
    return deposit(samples, building, resource, completed_at, source_ids=set(source_ids) if source_ids else None)


def construction(samples, command):
    second = command["game_s"]
    kind = command["building"]
    proof = dict(sequence=command["sequence"], site=command["point"], actor=command["actors"][0],
                 resource_id=command["resource_id"], resource_position=command.get("resource_position"),
                 visible_group=command.get("visible_group", []),
                 command_s=second, wood_cost=None, expected_wood_cost=None, foundation=None, construction_s=None,
                 completed_s=None, deposit=None)
    old_ids = set()
    for sample in samples:
        if sample.game_s < second:
            old_ids.update(sample.records(kind))
        if second <= sample.game_s <= second + 6 and sample.receipt:
            receipt = sample.receipt
            if receipt["sequence"] == command["sequence"] and "wood_before" in receipt:
                paid = receipt["wood_before"] - sample.wood
                expected = sample.building_cost(kind)
                proof["expected_wood_cost"] = expected
                if paid == expected:
                    proof["wood_cost"] = paid
    latest = None
    for sample in samples:
        if sample.game_s < second:
            continue
        buildings = [unit for ident, unit in sample.records(kind).items()
                     if ident not in old_ids and dist(unit["position"][:2], command["point"]) <= 1.6]
        if not buildings:
            continue
        unit = min(buildings, key=lambda row: dist(row["position"][:2], command["point"]))
        if proof["foundation"] is None and not complete(unit):
            proof["foundation"] = dict(id=unit["id"], game_s=sample.game_s, position=unit["position"],
                                       points=unit["build_points"], hp=unit["hit_points"])
        foundation = proof["foundation"]
        if foundation is None or foundation["id"] != unit["id"]:
            continue
        worker = sample.entities.get(proof["actor"])
        if worker and constructing(worker) and (
            worker["target"] == unit["id"] or dist(worker["position"][:2], unit["position"][:2]) < 3
        ):
            if proof["construction_s"] is None:
                proof["construction_s"] = sample.game_s
        if complete(unit):
            proof["completed_s"] = sample.game_s
            proof["completed_points"] = unit["build_points"]
            proof["completed_hp"] = unit["hit_points"]
            latest = unit
            break
    if latest:
        proof["deposit"] = dropoff_delivery(samples, latest, command, proof["completed_s"])
    anchor = command.get("resource_position")
    center = proof["foundation"]["position"][:2] if proof["foundation"] else command["point"]
    proof["resource_group_fit"] = (anchor is not None and dist(anchor, center) <= 4.5
                                   and (kind != "lumber_camp" or len(proof["visible_group"]) >= 5))
    proof["verified"] = proof["resource_group_fit"] and all(proof[key] is not None for key in (
        "wood_cost", "foundation", "construction_s", "completed_s", "deposit"
    ))
    return proof


def evaluate_build(samples, commands):
    results = {}
    for kind in BUILDINGS:
        records = [construction(samples, command) for command in commands
                   if command["action"] == "build" and command["building"] == kind]
        if records:
            results[kind] = max(records, key=lambda record: (
                record["verified"], record["resource_group_fit"], record["deposit"] is not None,
                record["completed_s"] is not None,
                record["foundation"] is not None, record["sequence"]
            ))
    return dict(verified=bool(results.get("lumber_camp", {}).get("verified")), buildings=results)
