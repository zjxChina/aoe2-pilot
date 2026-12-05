"""Turn acknowledged placement requests into observations about distinct sites."""

from math import dist, floor

from .build_evidence import complete, dropoff_delivery
from ..actions.building_space import FOOTPRINT_WIDTHS, footprint_obstacles
from ..bridge.xs_bridge import BUILDINGS, constructing, idle


PLACEMENT_WAIT_GAME_S = 18


def tile(point):
    return tuple(floor(value) for value in point[:2])


def service_sources(order):
    source_ids = (order.get("site_resource") or {}).get("source_ids") or order.get("visible_group")
    if not source_ids and order.get("resource_id") is not None:
        source_ids = [order["resource_id"]]
    return source_ids or []


def before_placement(sample, order):
    if sample.game_s != order["game_s"]:
        return sample.game_s < order["game_s"]
    sequence = order.get("sequence")
    observed_sequence = (sample.receipt or {}).get("sequence")
    return sequence is not None and observed_sequence is not None and observed_sequence < sequence


def last_immediate_worker_orders(commands, game_s):
    worker_actions = {"build", "continue_build", "gather", "worker_move", "stop"}
    return {actor: order for order in commands if order["action"] in worker_actions and not order.get("queue")
            and order["game_s"] <= game_s for actor in order.get("actors", ())}


def placement_record(snapshot, history, kind, site, attempts, immediate_orders=None):
    latest = attempts[-1]
    prior_ids = set()
    new_structure = None
    completed_at = None
    for sample in history:
        if new_structure is None:
            matching = [row for row in sample.records(kind).values() if tile(row["position"]) == site]
            if before_placement(sample, latest):
                prior_ids.update(row["id"] for row in matching)
                continue
            observed = next((row for row in matching if row["id"] not in prior_ids), None)
        else:
            observed = sample.entities.get(new_structure["id"])
        if observed and observed["kind"] == kind:
            new_structure = observed
            if complete(observed):
                completed_at = sample.game_s
                break

    waited = snapshot.game_s - latest["game_s"]
    matured = sum(snapshot.game_s - order["game_s"] >= PLACEMENT_WAIT_GAME_S for order in attempts)
    actor = latest["actors"][0]
    latest_actor = snapshot.records("worker").get(actor, {})
    immediate = (immediate_orders or {}).get(actor, {})
    replaced = (immediate.get("game_s", -1), immediate.get("sequence", -1)) > (latest["game_s"], latest.get("sequence", -1))
    queue_waiting = latest.get("queue") and latest_actor and not replaced and not idle(latest_actor)
    builder_busy = constructing(latest_actor)
    other_structure = None
    if builder_busy:
        targets = [snapshot.entities.get(latest_actor.get(key), {}) for key in ("target", "secondary_target")]
        structures = [row for row in targets if row.get("kind") in FOOTPRINT_WIDTHS]
        if structures and all(row["id"] in prior_ids or row["kind"] != kind or tile(row["position"]) != site
                              for row in structures):
            other_structure = structures[0]["id"]
            builder_busy = False
    if new_structure:
        state = "completed" if complete(new_structure) else "foundation_seen"
    elif waited >= PLACEMENT_WAIT_GAME_S and not builder_busy and not queue_waiting:
        state = "no_foundation_seen"
    else:
        state = "sent_pending"

    record = dict(building=kind, point=latest["point"], tile=site, attempts=len(attempts),
                  last_sent_game_s=latest["game_s"], checked_attempts=matured, state=state)
    record.update({key: latest[key] for key in ("action_id", "sequence") if key in latest})
    if latest.get("queue"):
        record.update(queue_after=latest.get("queue_after"), queue_waiting=bool(queue_waiting and not new_structure))
    if kind in BUILDINGS and (source_ids := service_sources(latest)):
        record["service_source_ids"] = source_ids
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
        if other_structure is not None:
            record["builder_other_structure_id"] = other_structure
    return record


def pending_duplicate(snapshot, samples, commands, decision):
    kind, site = decision["building"], tile(decision["point"])
    attempts = [order for order in commands if order["action"] == "build"
                and order["building"] == kind and order["game_s"] <= snapshot.game_s
                and tile(order["point"]) == site]
    if not attempts or attempts[-1]["actors"] != decision["actors"]:
        return None
    history = [sample for sample in samples if sample.game_s < snapshot.game_s] + [snapshot]
    record = placement_record(snapshot, history, kind, site, attempts, last_immediate_worker_orders(commands, snapshot.game_s))
    return record if record["state"] == "sent_pending" else None


def placement_history(snapshot, samples, commands):
    sites = {}
    for order in commands:
        if order["action"] == "build" and order["game_s"] <= snapshot.game_s:
            sites.setdefault((order["building"], tile(order["point"])), []).append(order)

    history = [sample for sample in samples if sample.game_s < snapshot.game_s] + [snapshot]
    immediate = last_immediate_worker_orders(commands, snapshot.game_s)
    return [placement_record(snapshot, history, kind, site, attempts, immediate)
            for (kind, site), attempts in sites.items()]


def summarize_placements(feedback):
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


def recent_placements(snapshot, samples, commands):
    return summarize_placements(placement_history(snapshot, samples, commands))


def placement_constraints(recent, pending, sent):
    """Keep all pending footprints and every accepted build in the current batch."""
    batch = []
    for order in sent:
        if order["action"] == "build":
            site = dict(building=order["building"], point=order["point"], state="sent_pending")
            if source_ids := service_sources(order):
                site["service_source_ids"] = source_ids
            batch.append(site)
    return [*(site for site in recent if site["state"] != "sent_pending"), *pending, *batch]
