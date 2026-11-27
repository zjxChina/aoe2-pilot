"""Turn acknowledged placement requests into observations about distinct sites."""

from math import dist, floor

from .build_evidence import complete, dropoff_delivery
from ..actions.building_space import footprint_obstacles
from ..bridge.xs_bridge import BUILDINGS


PLACEMENT_WAIT_GAME_S = 18


def tile(point):
    return tuple(floor(value) for value in point[:2])


def placement_record(snapshot, history, kind, site, attempts):
    first, latest = attempts[0], attempts[-1]
    prior_ids = set()
    new_structure = None
    completed_at = None
    for sample in history:
        matching = [row for row in sample.records(kind).values() if tile(row["position"]) == site]
        if sample.game_s < first["game_s"]:
            prior_ids.update(row["id"] for row in matching)
            continue
        observed = next((row for row in matching if row["id"] not in prior_ids), None)
        if observed:
            new_structure = observed
            if complete(observed):
                completed_at = sample.game_s
                break

    waited = snapshot.game_s - latest["game_s"]
    matured = sum(snapshot.game_s - order["game_s"] >= PLACEMENT_WAIT_GAME_S for order in attempts)
    latest_actor = snapshot.records("worker").get(latest["actors"][0], {})
    builder_busy = latest_actor.get("action") == 602 or latest_actor.get("order") == 702
    if new_structure:
        state = "completed" if complete(new_structure) else "foundation_seen"
    elif waited >= PLACEMENT_WAIT_GAME_S and not builder_busy:
        state = "no_foundation_seen"
    else:
        state = "sent_pending"

    record = dict(building=kind, point=latest["point"], tile=site, attempts=len(attempts),
                  last_sent_game_s=latest["game_s"], checked_attempts=matured, state=state)
    if latest.get("resource_position") is not None:
        record["resource_anchor_distance"] = round(dist(latest["point"], latest["resource_position"]), 1)
        record["nearby_visible_resources"] = len(latest.get("visible_group", ()))
    if latest.get("site_grounding"):
        record["location"] = {key: latest["site_grounding"][key] for key in ("site", "region")}
    if latest.get("site_dropoff"):
        record["farm_dropoff"] = latest["site_dropoff"]
    if new_structure:
        record["structure_id"] = new_structure["id"]
        if completed_at is not None and kind in BUILDINGS:
            delivery = dropoff_delivery(history, new_structure, latest, completed_at)
            record["delivery"] = ({key: delivery[key] for key in ("resource", "worker_id", "game_s")}
                                  if delivery else None)
    elif state == "no_foundation_seen":
        record["known_obstacles"] = footprint_obstacles(snapshot, latest["point"], kind)
    return record


def pending_duplicate(snapshot, samples, commands, decision):
    kind, site = decision["building"], tile(decision["point"])
    attempts = [order for order in commands if order.get("building") == kind and order["game_s"] <= snapshot.game_s
                and tile(order["point"]) == site]
    if not attempts or attempts[-1]["actors"] != decision["actors"]:
        return None
    history = [sample for sample in samples if sample.game_s < snapshot.game_s] + [snapshot]
    record = placement_record(snapshot, history, kind, site, attempts)
    return record if record["state"] == "sent_pending" else None


def recent_placements(snapshot, samples, commands):
    sites = {}
    for order in commands:
        if order["action"] == "build" and order["game_s"] <= snapshot.game_s:
            sites.setdefault((order["building"], tile(order["point"])), []).append(order)

    history = [sample for sample in samples if sample.game_s < snapshot.game_s] + [snapshot]
    feedback = [placement_record(snapshot, history, kind, site, attempts)
                for (kind, site), attempts in sites.items()]

    # Group repeat attempts at each tile. Keep older failed sites alongside recent placements.
    failed = [row for row in feedback if row["state"] == "no_foundation_seen"]
    failed.sort(key=lambda row: (row["last_sent_game_s"], row["attempts"]), reverse=True)
    active = sorted((row for row in feedback if row["state"] != "no_foundation_seen"),
                    key=lambda row: row["last_sent_game_s"], reverse=True)
    # Repeated farm or housing attempts must not hide unresolved resource buildings.
    failed_dropoffs = {}
    for row in failed:
        if row["building"] in BUILDINGS:
            failed_dropoffs.setdefault(row["building"], row)
    prioritized = list(failed_dropoffs.values())
    remaining = [row for row in failed if row not in prioritized]
    active_dropoffs = {}
    for row in active:
        if row["building"] in BUILDINGS:
            active_dropoffs.setdefault(row["building"], row)
    return (prioritized + remaining)[:4] + active[:2] + [row for row in active_dropoffs.values() if row not in active[:2]]
