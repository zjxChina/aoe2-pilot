"""Distinguish workers without progress from the game's idle flag."""

from itertools import chain
from math import dist

from ..bridge.xs_bridge import LABELS, SOURCES, STOCK_BY_SOURCE, available_worker, idle
from ..trials.build_evidence import available_dropoff, complete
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


def source_status(kind, ident, row):
    details = dict(kind=kind, target=f"{LABELS[kind]}{ident}")
    quantity = RESOURCE_QUANTITY.get(kind)
    if quantity and (remaining := row.get(quantity, -1)) >= 0:
        details["remaining"] = remaining
    if kind == "hunt":
        life = row.get("life_state", "unknown")
        details.update(life_state=life, can_retaliate=False if life == "dead" else row.get("predator"))
    return details


def vacates_farm(farm, actors):
    return (farm["state"] == "occupied" and actors.issuperset(farm["workers"])
            and actors.issuperset(farm["possible_workers"]))


def worker_jobs(snapshot, samples, farms, *, actors=None, previous_view=None):
    """Read each worker's resource, source, and phase once from the same observation."""
    active = {ident: row for ident, row in snapshot.records("worker").items()
              if (actors is None or ident in actors) and not idle(row) and available_worker(row, reassign=True)}
    kinds = worker_target_kinds(snapshot, samples, active)
    possible_farms = {actor: ident for ident, state in farms.items() for actor in state["possible_workers"]}
    jobs = {}
    for ident, worker in active.items():
        primary, secondary = worker["target"], worker.get("secondary_target", -1)
        carried = {stock: worker[stock] for stock in SOURCES if worker.get(stock, 0) > 0}
        stock = STOCK_BY_SOURCE.get(kinds.get(primary))
        if stock is None:
            stock = next(iter(carried)) if len(carried) == 1 else STOCK_BY_SOURCE.get(kinds.get(secondary))
        dropoff = next((target for target in (primary, secondary) if stock in carried
                        and available_dropoff(snapshot.entities.get(target, {}), stock)), None)
        source = primary if stock and STOCK_BY_SOURCE.get(kinds.get(primary)) == stock else None
        inferred = False
        if source is None and stock:
            if STOCK_BY_SOURCE.get(kinds.get(secondary)) == stock:
                source = secondary
            elif stock == "food" and stock in carried and (dropoff is not None or primary == -1):
                source = possible_farms.get(ident)
                inferred = source is not None

        job = dict(phase="unknown", source_status="source_unconfirmed")
        if stock:
            job.update(resource=stock, phase="source_unconfirmed")
        if carried:
            job["carrying"] = carried
        if source is not None:
            kind = "farm" if inferred else kinds[source]
            target = snapshot.entities.get(source)
            job.update(source_status(kind, source, target or {}), source_id=source)
            if not inferred and target is not None:
                if kind == "farm" and complete(target):
                    job.update(phase="assigned", source_status="farm_target_confirmed")
                elif job.get("remaining") == 0:
                    job.update(phase="depleted", source_status="target_depleted")
                elif job.get("remaining", 0) > 0:
                    job.update(phase="assigned", source_status="resource_target_confirmed")
            if inferred:
                job["source_unconfirmed"] = True
            if kind == "farm" and (farm := farms.get(source)) and vacates_farm(farm, {ident}):
                job["farm_would_open_if_reassigned"] = True
            if target is None and previous_view is not None:
                old = previous_view.entities.get(source, {})
                if old.get("kind") == kind:
                    job["last_seen_source"] = dict(source_status(kind, source, old), game_s=previous_view.game_s)
        if dropoff is not None:
            job.update(phase="returning_to_dropoff", dropoff_id=dropoff)
        jobs[ident] = job
    return jobs


def gathering_workers(snapshot, samples, workers, *, jobs=None):
    """Group current roles from the shared worker observation."""
    if jobs is None:
        jobs = worker_jobs(snapshot, samples, {}, actors=workers)
    groups = {resource: [] for resource in SOURCES}
    other = 0
    for ident, job in jobs.items():
        resource = job.get("resource")
        if resource is None:
            other += 1
        else:
            groups[resource].append(ident)
    return {resource: sorted(ids) for resource, ids in groups.items()}, other


def workforce_context(snapshot, samples, *, jobs=None):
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
    groups, other = gathering_workers(snapshot, samples, workers, jobs=jobs)
    return dict(total=len(workers), gathering_by_resource={resource: len(ids) for resource, ids in groups.items()},
                gatherer_ids_by_resource=groups, other_or_unknown=other,
                carried_by_resource={resource: sum(row.get(resource, 0) for row in workers.values())
                                     for resource in SOURCES},
                idle_ids=sorted(ident for ident, worker in workers.items() if idle(worker)),
                stalled_ids=sorted(stalled), stall_window_game_s=snapshot.game_s - recent[0].game_s)


def observed_actor_jobs(actors, snapshot, allocation, worker_states):
    resources = allocation["resources"]
    jobs = {ident: kind for kind, data in resources.items() for ident in data["worker_ids"]}
    staffing = allocation["staffing"]
    current_jobs = []
    for ident in actors:
        worker = snapshot.entities.get(ident)
        if worker is None or worker["kind"] != "worker":
            current_jobs.append(dict(id=ident, job="not_observed"))
            continue
        can_reassign = available_worker(worker, reassign=True)
        if ident in staffing["idle_ids"]:
            job = "idle"
        elif ident in staffing["stalled_ids"]:
            job = "stalled"
        elif not can_reassign:
            job = "building"
        else:
            job = jobs.get(ident, "unknown")
        detail = dict(id=ident, job=job, available_for_reassign=can_reassign)
        state = worker_states.get(ident, {})
        if (target := state.get("source_id", worker["target"])) >= 0:
            detail["target_id"] = target
        if job in resources:
            detail.update({key: state[key] for key in ("phase", "source_status", "dropoff_id") if key in state})
        current_jobs.append(detail)
    return current_jobs


def assignment_status(job):
    """A worker delivering the last load is still assigned until the return ends."""
    return "returning_to_dropoff" if job.get("phase") == "returning_to_dropoff" else job.get("source_status")


def worker_resource(worker, job):
    """Use the staffing plan's definition of work when projecting a new assignment."""
    if assignment_status(job) == "target_depleted":
        return "target_depleted"
    return job.get("resource") or ("idle" if worker is not None and idle(worker) else "unknown")


def work_source_status(jobs, worker_ids):
    """Group the states already read for individual workers."""
    status = {}
    for ident in worker_ids:
        state = assignment_status(jobs[ident])
        status.setdefault(state, []).append(ident)
    return status


def recent_dispatch(snapshot, samples, commands, *, window_game_s):
    order = next((command for command in reversed(commands) if command["action"] == "gather"
                  and not command.get("queue") and 0 <= snapshot.game_s - command["game_s"] <= window_game_s), None)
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
