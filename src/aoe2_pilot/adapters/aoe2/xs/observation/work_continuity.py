"""Describe current jobs and the work affected by an accepted reassignment."""

from collections import Counter

from ..bridge.xs_bridge import LABELS, SOURCES, STOCK_BY_SOURCE, idle
from ..trials.build_evidence import construction_workers
from .farm_work import farm_assignments
from .food_transition import visible_carcasses
from .observed_event import event_history, food_source_deliveries, worker_deliveries
from .workforce import gathering_workers, source_status, vacates_farm, worker_jobs


def worker_resource(worker, job):
    return job.get("resource") or ("idle" if worker is not None and idle(worker) else "unknown")


def farm_staffing_choices(workers, jobs):
    """Group eligible workers by their observed job and show what one assignment changes."""
    groups = {}
    for actor, worker in sorted(workers.items()):
        resource = worker_resource(worker, jobs.get(actor, {}))
        groups.setdefault(resource, []).append(actor)
    return {resource: dict(worker_ids=actors, food_workers_delta_if_assigned=None if resource == "unknown"
                           else int(resource != "food")) for resource, actors in groups.items()}


def carcass_staffing_change(decision, snapshot, jobs, prior):
    """Project whether this immediate order leaves a still-edible carcass without its workers."""
    carcasses = visible_carcasses(snapshot)
    assigned = {ident: set() for ident in carcasses}
    for actor, job in jobs.items():
        source = job.get("source_id")
        if source in assigned and not job.get("source_unconfirmed"):
            assigned[source].add(actor)
    for action in prior:
        if action.get("queue"):
            continue
        actors = action["actors"]
        for workers in assigned.values():
            workers.difference_update(actors)
        target = action.get("target")
        if action["action"] == "gather" and target in assigned:
            assigned[target].update(actors)
    actors = set(decision["actors"])
    target = decision["target"] if decision["action"] == "gather" else None
    return [dict(target=f"{LABELS[carcasses[ident]['kind']]}{ident}", remaining=carcasses[ident]["food"],
                 workers_before=sorted(workers), workers_after=[])
            for ident, workers in assigned.items() if ident != target and workers and workers <= actors]


def preview_work_assignment(decision, snapshot, jobs, *, prior=()):
    """Compare the selected workers' resource roles if a checked proposal takes effect."""
    action = decision["action"]
    if action not in ("gather", "build", "continue_build", "worker_move", "stop"):
        return None
    actors = decision["actors"]
    before = Counter(worker_resource(snapshot.entities.get(actor), jobs.get(actor, {})) for actor in actors)
    resource = STOCK_BY_SOURCE.get(decision.get("resource"))
    target = {"resource": resource} if action == "gather" else {}
    preview = dict(previous_jobs=dict(before), **target)
    if decision.get("queue"):
        return dict(preview, timing="after_current_work")

    active_resource = resource if action == "gather" else None
    delta = None if before["unknown"] else {
        stock: (len(actors) if stock == active_resource else 0) - before[stock]
        for stock in SOURCES if stock in before or stock == active_resource
    }
    preview["resource_worker_delta_if_applied"] = delta
    if (before["food"] or before["unknown"]) and (unattended := carcass_staffing_change(decision, snapshot, jobs, prior)):
        preview["carcasses_left_unattended"] = unattended
    if action == "build":
        later_resource = "food" if decision["building"] == "farm" else resource
        if later_resource is not None:
            later_delta = None if delta is None else dict(delta, **{later_resource: len(actors) - before[later_resource]})
            preview["after_construction_if_gathering"] = dict(resource=later_resource, resource_worker_delta=later_delta)
    return preview


def reassignment_review(decision, current, observed, samples):
    """Project changes using only the actors actually in the outgoing packet."""
    action = decision["action"]
    construction = action in ("build", "continue_build")
    moves_worker = action in ("worker_move", "stop")
    builds_farm = action == "build" and decision.get("building") == "farm"
    if decision.get("queue") or (action != "gather" and not construction and not moves_worker):
        return None
    target = None if construction else decision["target"]
    destination = None if construction else decision.get("resource")
    target_farm = destination == "farm"
    reassign = decision.get("reassign", False) or action == "stop"
    if not (construction or target_farm or reassign):
        return None
    actors = set(decision["actors"])
    farms = farm_assignments(current, observed)
    jobs = (worker_jobs(current, samples, farms, actors=decision["actors"], previous_view=observed)
            if reassign or construction else {})
    destination_tag = f"{LABELS[destination]}{target}" if destination in LABELS else None
    previous_jobs = []
    for actor, job in jobs.items():
        if not construction and job.get("target") == destination_tag:
            continue
        entry = dict(worker=actor, **job)
        if entry.get("kind") == "farm":
            entry.setdefault("remaining", None)
        previous_jobs.append(entry)
    vacated = [farm for farm, row in sorted(farms.items()) if farm != target and vacates_farm(row, actors)]
    filled = [target] if target_farm and farms.get(target, {}).get("state") == "open" else []
    if not (previous_jobs or vacated or filled or builds_farm):
        return None
    review = dict(previous_jobs=previous_jobs)
    if destination in LABELS:
        review["destination"] = source_status(destination, target, current.entities.get(target, {}))
    if target_farm or builds_farm:
        roles = [worker_resource(current.entities.get(actor), jobs.get(actor, {})) for actor in decision["actors"]]
        food_before = None if "unknown" in roles else roles.count("food")
        review["food_workers_delta_if_assigned"] = None if food_before is None else len(roles) - food_before
        if builds_farm:
            review["food_workers_delta_while_building"] = None if food_before is None else -food_before
    if target_farm or builds_farm or (construction and (vacated or any(
            STOCK_BY_SOURCE.get(job.get("kind")) == "food" for job in previous_jobs))):
        groups, _ = gathering_workers(current, samples, current.records("worker"))
        review.update(food_workers_before=len(groups["food"]), before_game_s=current.game_s)
    if vacated or filled:
        review.update(farms_vacated_if_applied=vacated, farms_filled_if_applied=filled,
                      expected_vacancy_delta=len(vacated) - len(filled))
    return review


def queued_gather_requests(snapshot, commands):
    """Show the latest reported queue request for workers still on its construction job."""
    working = construction_workers(snapshot)
    result = []
    for order in reversed(commands):
        for actor in order.get("actors", ()):
            foundation = working.pop(actor, None)
            if (order["action"] == "gather" and order.get("queue") and foundation is not None
                    and foundation == order["queue_foundation_id"]):
                result.append(dict(actor=actor, target=order["target"], resource=order["resource"], action_id=order["action_id"],
                                   queue_after=order["queue_after"], foundation_id=foundation))
        if not working:
            break
    return result


def recent_worker_queue_requests(snapshot, commands):
    workers = snapshot.records("worker")
    closed = set()
    requests = []
    for order in reversed(commands):
        if order["action"] not in ("gather", "worker_move", "build", "continue_build", "stop"):
            continue
        for actor in order.get("actors", ()):
            if actor not in workers or actor in closed:
                continue
            if not order.get("queue"):
                closed.add(actor)
                continue
            if idle(workers[actor]) and snapshot.game_s - order["game_s"] >= 18:
                continue
            # The XS reply only proves submission to the engine. The live queue is not exposed here.
            entry = {key: order[key] for key in ("action_id", "action", "target", "site", "point", "queue_after", "building")
                     if key in order and order[key] != -1}
            if resource := order.get("resource"):
                entry["resource"] = resource
            if (source := order.get("queue_after_targets", {}).get(str(actor))) is not None:
                entry["queue_after_target"] = source
            requests.append(dict(entry, actor=actor, requested_game_s=order["game_s"]))
    return list(reversed(requests))


def farm_queued_followup(order, requests, farm):
    """Link the builder's queued gather to this farm while the queue has not been superseded."""
    action_id = order.get("action_id")
    if action_id is None:
        return None
    builder = order["actors"][0]
    followup = None
    for request in requests:
        if request["actor"] == builder and request.get("queue_after") == action_id:
            action_id = request["action_id"]
            if request["action"] == "gather":
                followup = request
    if followup is None:
        return None
    if followup.get("resource") == "farm" and followup["target"] == farm.get("structure_id"):
        return None
    other_workers = set(farm.get("assigned_worker_ids", ())) - {builder}
    possible_workers = set(farm.get("possible_worker_ids", ())) - {builder}
    needs_worker = None if not other_workers and possible_workers else not other_workers
    assigned_delta = (farm.get("work_reassignment") or {}).get("food_workers_delta_if_assigned")
    next_resource = STOCK_BY_SOURCE.get(followup.get("resource"))
    food_delta = None if assigned_delta is None or next_resource is None else assigned_delta - int(next_resource != "food")
    return dict(action_id=followup["action_id"], resource=followup.get("resource"), target=followup["target"],
                needs_worker_if_builder_moves=needs_worker, food_workers_delta_if_followup_runs=food_delta)


def build_work_reassignment(order, samples):
    """Read the accepted order's staffing baseline or recover it from a recent earlier sample."""
    if "work_reassignment" in order:
        return order["work_reassignment"]
    before = next((sample for sample in reversed(samples) if sample.game_s < order["game_s"]), None)
    if before is None or order["game_s"] - before.game_s > 5:
        return None
    if not all(before.entities.get(actor, {}).get("kind") == "worker" for actor in order["actors"]):
        return None
    return reassignment_review(order, before, before, samples)


def accepted_reassignment(review, commands, turn):
    if "expected_vacancy_delta" not in review:
        return review
    earlier_delta = sum((row.get("work_reassignment") or {}).get("expected_vacancy_delta", 0)
                        for row in reversed(commands) if row.get("turn") == turn)
    return dict(review, batch_accepted_expected_vacancy_delta=earlier_delta + review["expected_vacancy_delta"])


def recent_resource_reassignments(commands, resources, *, linked=(), limit=3):
    """Offer accepted transfers the model can explicitly link to a later review."""
    result = []
    for order in reversed(commands):
        ident = order.get("action_id")
        if order["action"] != "gather" or order.get("queue") or not ident or ident in linked:
            continue
        if (destination := STOCK_BY_SOURCE.get(order.get("resource"))) is None:
            continue
        present = resources[destination]["worker_ids"]
        actors = order["actors"]
        prior = {job["worker"]: job["resource"] for job in (order.get("work_reassignment") or {}).get("previous_jobs", ())
                 if job["worker"] in actors and job.get("resource") not in (None, destination)}
        if prior and (at_destination := [actor for actor in actors if actor in present]):
            result.append(dict(action_id=ident, game_s=order["game_s"], actors=actors, from_resources=prior,
                               resource=destination, currently_assigned=at_destination))
            if len(result) == limit:
                break
    return result


def observed_reassignment(review, farms, *, food_workers=None):
    affected = (*review.get("farms_vacated_if_applied", ()), *review.get("farms_filled_if_applied", ()))
    result = dict(review)
    if affected:
        result["current_farm_states"] = {farm: farms.get(farm, {}).get("state", "unobserved") for farm in affected}
        if occupants := {farm: farms[farm]["workers"] for farm in affected if farms.get(farm, {}).get("workers")}:
            result["current_farm_workers"] = occupants
    if food_workers is not None and "food_workers_before" in review:
        result.update(food_workers_now=food_workers, food_workers_net_change=food_workers - review["food_workers_before"])
    return result


def food_handoffs(snapshot, samples, commands, construction):
    """Report first deliveries for the latest accepted food source assignments."""
    sites = {site.get("sequence"): site for site in construction}
    result = []
    seen = set()
    for order in reversed(commands):
        second = order["game_s"]
        if second > snapshot.game_s:
            continue
        action = order["action"]
        kind, target = order.get("resource"), order.get("target")
        structure_id = None
        if action == "assign_farm":
            kind = "farm"
        actors = order.get("actors", ())
        key = kind, target
        if action in ("gather", "assign_farm") and kind in SOURCES["food"] and type(target) is int:
            source_ids = {target}
        elif action == "build" and order["building"] in ("farm", "mill"):
            site = sites.get(order.get("sequence"), {})
            key = order["building"], tuple(order["point"])
            if site.get("state") == "no_foundation_seen":
                continue
            if order["building"] == "farm":
                kind, target = "farm", site.get("structure_id")
                source_ids = {target} if target is not None else set()
            else:
                target, structure_id = None, site.get("structure_id")
                source_ids = set(site.get("service_source_ids", ()))
                if not source_ids:
                    continue
        else:
            continue
        if key in seen:
            continue
        seen.add(key)
        evidence = (food_source_deliveries(event_history(snapshot, samples, second), actors, source_ids=source_ids)
                    if source_ids else {})
        row = dict(ordered_game_s=second, worker_ids=actors, source_ids=sorted(source_ids),
                   state="awaiting_first_delivery")
        if (ident := order.get("action_id")) is not None:
            row["action_id"] = ident
        if kind in SOURCES["food"] and target is not None:
            row["target"] = f"{LABELS[kind]}{target}"
        if structure_id is not None:
            row["structure_id"] = structure_id
        if evidence:
            row.update(state="first_delivery_observed", first_delivery=min(
                evidence.values(), key=lambda event: (event["game_s"], event["worker_id"])))
        result.append(row)
        if len(result) == 2:
            break
    return result


def delivery_review(plan, snapshot, samples):
    """Use witnessed deposits by the selected workers, never a stock rise alone."""
    history = event_history(snapshot, samples, plan["since_game_s"])
    return worker_deliveries(history, plan["resource"], plan["actors"])
