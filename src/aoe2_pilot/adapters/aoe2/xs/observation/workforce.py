"""Distinguish workers without progress from the game's idle flag."""

from itertools import chain
from math import dist

from ..bridge.xs_bridge import LABELS, SOURCES, STOCK_BY_SOURCE, available_worker, idle
from ..trials.build_evidence import DROP_OFFS, complete
from .game_observation import RESOURCE_QUANTITY


STALL_SECONDS = 20


def worker_target_kinds(snapshot, samples, workers):
    """Resolve worker target types from current and earlier sightings."""
    targets = {ident for row in workers.values() for ident in (row["target"], row.get("secondary_target", -1))
               if ident >= 0}
    known = {}
    for view in chain((snapshot,), reversed(samples)):
        if view.game_s > snapshot.game_s:
            continue
        found = targets & view.entities.keys()
        known.update((ident, view.entities[ident]["kind"]) for ident in found)
        targets -= found
        if not targets:
            break
    return known


def gathering_workers(snapshot, samples, workers):
    """Group workers by current orders or loads, using sightings only to resolve target types."""
    known = worker_target_kinds(snapshot, samples, workers)
    groups = {resource: [] for resource in SOURCES}
    other = 0
    for row in workers.values():
        if idle(row) or not available_worker(row, reassign=True):
            continue
        resource = STOCK_BY_SOURCE.get(known.get(row["target"]))
        if resource is None:
            loads = [resource for resource in SOURCES if row.get(resource, 0) > 0]
            resource = loads[0] if len(loads) == 1 else STOCK_BY_SOURCE.get(known.get(row.get("secondary_target")))
        if resource is None:
            other += 1
        else:
            groups[resource].append(row["id"])
    return {resource: sorted(ids) for resource, ids in groups.items()}, other


def workforce_context(snapshot, samples):
    workers = snapshot.records("worker")
    recent = [sample for sample in samples
              if snapshot.game_s - STALL_SECONDS <= sample.game_s < snapshot.game_s] + [snapshot]
    enough_history = (snapshot.game_s - recent[0].game_s >= STALL_SECONDS - 2
                      and all(after.game_s - before.game_s <= 5 for before, after in zip(recent, recent[1:])))
    stalled = []
    if enough_history:
        for ident, worker in workers.items():
            if idle(worker):
                continue
            history = (sample.entities.get(ident) for sample in recent)
            if all(row is not None and available_worker(row, reassign=True) and row["target"] == -1
                   and not any(row.get(resource, 0) for resource in ("food", "wood", "gold", "stone"))
                   and dist(row["position"][:2], worker["position"][:2]) < 0.5 for row in history):
                stalled.append(ident)
    groups, other = gathering_workers(snapshot, samples, workers)
    return dict(total=len(workers), gathering_by_resource={resource: len(ids) for resource, ids in groups.items()},
                gatherer_ids_by_resource=groups, other_or_unknown=other,
                carried_by_resource={resource: sum(row.get(resource, 0) for row in workers.values())
                                     for resource in SOURCES},
                idle_ids=sorted(ident for ident, worker in workers.items() if idle(worker)),
                stalled_ids=sorted(stalled), stall_window_game_s=snapshot.game_s - recent[0].game_s)


def work_source_status(snapshot, resource, worker_ids):
    """Check the source separately from the worker's recorded role."""
    status = {}
    for ident in worker_ids:
        worker = snapshot.entities[ident]
        target = snapshot.entities.get(worker["target"], {})
        secondary = snapshot.entities.get(worker.get("secondary_target"), {})
        kind = target.get("kind")
        quantity = RESOURCE_QUANTITY.get(kind)
        if worker.get(resource, 0) > 0 and any(
            row.get("kind") in DROP_OFFS[resource] and (row["kind"] == "town_center" or complete(row))
            for row in (target, secondary)
        ):
            state = "returning_to_dropoff"
        elif kind == "farm" and resource == "food" and complete(target):
            state = "farm_target_confirmed"
        elif kind in SOURCES[resource] and quantity and target[quantity] > 0:
            state = "resource_target_confirmed"
        elif kind in SOURCES[resource] and quantity:
            state = "target_depleted"
        else:
            state = "source_unconfirmed"
        status.setdefault(state, []).append(ident)
    return status


def recent_dispatch(snapshot, samples, commands, *, window_game_s):
    order = next((command for command in reversed(commands) if command["action"] == "gather"
                  and 0 <= snapshot.game_s - command["game_s"] <= window_game_s), None)
    if order is None:
        return None
    actors = order["actors"]
    before = next((view for view in reversed(samples) if view.game_s < order["game_s"]), None)
    previous = {}
    if before is not None and order["game_s"] - before.game_s <= 5:
        workers = {actor: before.entities[actor] for actor in actors
                   if before.entities.get(actor, {}).get("kind") == "worker"}
        groups, _ = gathering_workers(before, samples, workers)
        previous = {resource: ids for resource, ids in groups.items() if ids}
    return dict(game_s=order["game_s"], requested_resource=order["resource"], accepted_actors=actors,
                current_target_matches=[actor for actor in actors
                                        if snapshot.entities.get(actor, {}).get("target") == order["target"]],
                previous_recorded_jobs=previous)


def resource_allocation(workforce, economy, descriptions, *, rejected_targets=()):
    """Show the current workforce and available destinations for each resource together."""
    counts = workforce["gathering_by_resource"]
    worker_ids = workforce.get("gatherer_ids_by_resource", {})
    candidates = {resource: [] for resource in SOURCES}
    rejected = {resource: [] for resource in SOURCES}
    for row in descriptions:
        kind = row["kind"]
        resource = STOCK_BY_SOURCE.get(kind)
        if resource is None or (kind == "farm" and (row.get("work_state") != "open" or row.get("on_screen") is False)):
            continue
        tag = f"{LABELS[kind]}{row['id']}"
        candidates[resource].append(tag)
        if row["id"] in rejected_targets:
            rejected[resource].append(tag)
    rows = {}
    for resource, balance in economy["resources"].items():
        rows[resource] = dict(stock=balance["current_stock"], net=balance["net_change"],
                              income_seen=balance["observed_income"], spending_seen=balance["observed_spending"],
                              spending_by_action=balance.get("spending_by_action", {}),
                              carried_unbanked=workforce.get("carried_by_resource", {}).get(resource),
                              workers=counts.get(resource, 0), worker_ids=worker_ids.get(resource, []),
                              current_targets=candidates[resource])
        if rejected[resource]:
            rows[resource]["recently_rejected_targets"] = rejected[resource]
    return dict(window_game_s=economy["window_game_s"], resources=rows)


def staffing_context(workforce, production, allocation, farm_targets):
    """Show the backlog, available jobs and training cost in the same decision context."""
    centers = production["centers"]
    food = allocation["resources"]["food"]
    waiting = [row["accepted_pending_birth_at_least"] for row in centers]
    idle_ids, stalled_ids = workforce["idle_ids"], workforce["stalled_ids"]
    return dict(waiting_for_work=len(idle_ids) + len(stalled_ids), idle_ids=idle_ids, stalled_ids=stalled_ids,
                stall_window_game_s=workforce["stall_window_game_s"],
                pending_births_at_least=sum(count for count in waiting if count is not None),
                centers_with_unknown_pending_births=[row["id"] for row, count in zip(centers, waiting) if count is None],
                population_room=production["population_room"], villager_food_cost=production["villager_food_cost"],
                food_window=dict(game_seconds=allocation["window_game_s"], net=food["net"],
                                 incoming_confirmed=food["income_seen"],
                                 spent_confirmed=food["spending_seen"],
                                 training_spent_confirmed=food["spending_by_action"].get("train", 0)),
                resource_balance={resource: {key: data[key] for key in ("stock", "net", "workers") if key in data}
                                  for resource, data in allocation["resources"].items()},
                open_farm_ids=list(farm_targets),
                current_gather_targets={resource: [tag for tag in data["current_targets"]
                                                   if tag not in farm_targets
                                                   and tag not in data.get("recently_rejected_targets", ())][:3]
                                        for resource, data in allocation["resources"].items()})


def dispatch_descriptions(descriptions, allocation):
    rejected = {tag for resource in allocation["resources"].values()
                for tag in resource.get("recently_rejected_targets", ())}
    rows = []
    for row in descriptions:
        if row["tag"] in rejected:
            row = dict(row, dispatch_status="recently_rejected")
        rows.append(row)
    return rows
