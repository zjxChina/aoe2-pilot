"""Describe current jobs and the work affected by an accepted reassignment."""

from ..bridge.xs_bridge import LABELS, SOURCES, STOCK_BY_SOURCE, available_worker, idle
from ..trials.build_evidence import available_dropoff, iter_deposits
from .farm_work import farm_assignments
from .game_observation import RESOURCE_QUANTITY
from .work_area import reconciled_delivery_intervals
from .workforce import gathering_workers, worker_target_kinds


def source_status(kind, ident, row):
    details = dict(kind=kind, target=f"{LABELS[kind]}{ident}")
    quantity = RESOURCE_QUANTITY.get(kind)
    if quantity and (remaining := row.get(quantity, -1)) >= 0:
        details["remaining"] = remaining
    if kind == "hunt":
        life_state = row.get("life_state", "unknown")
        details.update(life_state=life_state, can_retaliate=False if life_state == "dead" else row.get("predator"))
    return details


def vacates_farm(farm, actors):
    return (farm["state"] == "occupied" and actors.issuperset(farm["workers"])
            and actors.issuperset(farm["possible_workers"]))


def worker_jobs(snapshot, samples, farms, *, actors=None, previous_view=None):
    workers = snapshot.records("worker")
    if actors is not None:
        workers = {actor: workers[actor] for actor in actors if actor in workers}
    active = {ident: row for ident, row in workers.items()
              if not idle(row) and available_worker(row, reassign=True)}
    kinds = worker_target_kinds(snapshot, samples, active)
    possible_farms = {worker: farm for farm, state in farms.items() for worker in state["possible_workers"]}
    jobs = {}
    for ident, worker in active.items():
        primary, secondary = worker["target"], worker.get("secondary_target", -1)
        carried = {stock: worker[stock] for stock in SOURCES if worker.get(stock, 0) > 0}
        returning = any(available_dropoff(snapshot.entities.get(primary, {}), stock) for stock in carried)
        source = primary
        kind = kinds.get(source)
        uncertain = False
        if kind not in STOCK_BY_SOURCE and (returning or (primary == -1 and carried)):
            source = secondary if kinds.get(secondary) in STOCK_BY_SOURCE else possible_farms.get(ident)
            kind = kinds.get(source, "farm" if source is not None else None)
            uncertain = source is not None and source != secondary
        job = {"phase": "returning_to_dropoff" if returning else "unknown"}
        if carried:
            job["carrying"] = carried
        if kind in STOCK_BY_SOURCE:
            target = snapshot.entities.get(source)
            job.update(source_status(kind, source, target or {}))
            if uncertain:
                job["source_unconfirmed"] = True
            if not returning:
                job["phase"] = "source_unconfirmed" if uncertain else "assigned"
            if job.get("remaining") == 0 and not returning:
                job["phase"] = "depleted"
            if kind == "farm" and (farm := farms.get(source)) and vacates_farm(farm, {ident}):
                job["farm_would_open_if_reassigned"] = True
            if target is None and previous_view is not None:
                previous_source = previous_view.entities.get(source, {})
                if previous_source.get("kind") == kind:
                    job["last_seen_source"] = dict(source_status(kind, source, previous_source),
                                                   game_s=previous_view.game_s)
        jobs[ident] = job
    return jobs


def reassignment_review(decision, current, observed, samples):
    """Project changes using only the actors actually in the outgoing packet."""
    action = decision["action"]
    construction = action in ("build", "continue_build")
    builds_farm = action == "build" and decision.get("building") == "farm"
    if action != "gather" and not construction:
        return None
    target = None if construction else decision["target"]
    destination = None if construction else decision.get("resource")
    target_farm = destination == "farm"
    reassign = decision.get("reassign", False)
    if not (construction or target_farm or reassign):
        return None
    actors = set(decision["actors"])
    farms = farm_assignments(current, observed)
    jobs = (worker_jobs(current, samples, farms, actors=decision["actors"], previous_view=observed)
            if reassign or construction else {})
    destination_tag = f"{LABELS[destination]}{target}" if destination in LABELS else None
    previous_jobs = [dict(worker=actor, **job) for actor, job in jobs.items()
                     if construction or job.get("target") != destination_tag]
    vacated = [farm for farm, row in sorted(farms.items()) if farm != target and vacates_farm(row, actors)]
    filled = [target] if target_farm and farms.get(target, {}).get("state") == "open" else []
    if not (previous_jobs or vacated or filled or builds_farm):
        return None
    review = dict(previous_jobs=previous_jobs)
    if destination in LABELS:
        review["destination"] = source_status(destination, target, current.entities.get(target, {}))
    if builds_farm or (construction and (vacated or any(STOCK_BY_SOURCE.get(job.get("kind")) == "food"
                                                       for job in previous_jobs))):
        groups, _ = gathering_workers(current, samples, current.records("worker"))
        review.update(food_workers_before=len(groups["food"]), before_game_s=current.game_s)
    if vacated or filled:
        review.update(farms_vacated_if_applied=vacated, farms_filled_if_applied=filled,
                      expected_vacancy_delta=len(vacated) - len(filled))
    return review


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


def delivery_review(plan, snapshot, samples):
    """Use witnessed deposits by the selected workers, never a stock rise alone."""
    resource, waiting_since = plan["resource"], plan["since_game_s"]
    actors = set(plan["actors"])
    history = [sample for sample in samples if waiting_since <= sample.game_s < snapshot.game_s] + [snapshot]
    valid_intervals = reconciled_delivery_intervals(history, resource)
    delivered = {}
    if valid_intervals:
        dropoffs = {row["id"]: row for index in valid_intervals for row in history[index + 1].entities.values()
                    if available_dropoff(row, resource)}
        for building in dropoffs.values():
            for event in iter_deposits(history, building, resource, waiting_since, worker_ids=actors,
                                       interval_indices=valid_intervals):
                actor, when = event["worker_id"], event["game_s"]
                if when < delivered.get(actor, float("inf")):
                    delivered[actor] = when
    return dict(delivery_game_s=delivered, unconfirmed_actors=sorted(actors - delivered.keys()))
