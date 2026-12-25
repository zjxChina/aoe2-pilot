"""Explain a rejected worker selection without choosing replacements or sending a retry."""

from ..actions.action_protocol import entity_reference
from ..bridge.xs_bridge import ACCEPTED_CODES, LABELS, SOURCES, STOCK_BY_SOURCE, available_worker
from .staffing_balance import assigned_workers, villager_job_options
from .workforce import worker_resource


def assignment_options(view, allocation, stock, reserved=(), *, blocked_farm=None):
    """Exclude earlier orders and newer farm occupancy seen during preflight."""
    staffing = allocation["staffing"]
    options = dict(game_s=view.snapshot.game_s, gather_targets=staffing["current_gather_targets"][stock])
    if stock != "food":
        return options
    taken = {f"{LABELS['farm']}{order['target']}" for order in reserved
             if order.get("action") == "gather" and order.get("resource") == "farm"}
    if blocked_farm:
        taken.add(f"{LABELS['farm']}{blocked_farm['id']}")
    options["open_farm_ids"] = [tag for tag in villager_job_options(allocation)["open_farm_ids"] if tag not in taken]
    if options["open_farm_ids"]:
        busy = {actor for order in reserved for actor in order.get("actors", ())}
        if blocked_farm:
            busy.update(blocked_farm["workers"])
        candidates = staffing.get("farm_jobs", {}).get("staffing_choices", {})
        options["available_by_job"] = {job: len(available) for job, entry in candidates.items()
                                       if entry["food_workers_delta_if_assigned"] == 1
                                       and (available := set(entry["worker_ids"]) - busy)}
        options["tool"] = "assign_farms 可用等长的 actors 和 farms 一人配一块空田，在岗改派填 reassign:true。"
    return options


def rejected_assignment(view, allocation, request, decision, plan, reserved=(), *, blocked_farm=None):
    """Summarize the original observation, including selections rejected before parsing."""
    action = request.get("action")
    if action not in ("gather", "assign_farm", "assign_farms") or request.get("queue"):
        return None
    actors = [request.get("actor")] if action == "assign_farm" else request.get("actors")
    if not isinstance(actors, list) or not actors or any(type(actor) is not int for actor in actors):
        return None
    proposal = decision or request
    ident = entity_reference(proposal.get("target"), view.targets)
    target = view.targets.get(ident, {})
    kind = target.get("kind") or proposal.get("resource")
    if action in ("assign_farm", "assign_farms"):
        kind = "farm"
    if not isinstance(kind, str):
        return None
    stock = STOCK_BY_SOURCE.get(kind, kind)
    if stock not in SOURCES:
        return None
    workers = []
    for actor in dict.fromkeys(actors):
        entity = view.targets.get(actor)
        job = view.worker_jobs.get(actor, {})
        role = worker_resource(entity, job) if entity and available_worker(entity, reassign=True) else "unavailable"
        row = dict(id=actor, job=role)
        if job.get("target") and not job.get("source_unconfirmed"):
            row["source"] = job["target"]
            if kind == "farm" and target.get("kind") == "farm" and job.get("source_status") == "farm_target_confirmed":
                row["change"] = "same_farm" if job["source_id"] == ident else "farm_switch"
        workers.append(row)
    count = len(assigned_workers(allocation)[stock])
    check = dict(game_s=view.snapshot.game_s, resource=stock, assigned=count, selected=workers)
    if plan:
        goal = plan["targets"][stock]
        check.update(target_workers=goal, gap=goal - count)
    if target.get("kind") == "farm" and ident in view.farm_states:
        farm = view.farm_states[ident]
        check["requested_farm"] = dict(target=f"{LABELS['farm']}{ident}", state=farm["state"],
                                       workers=farm["workers"])
    # Count distinct people new to the resource, not orders or positions in the request.
    if all(row["job"] not in ("unknown", "unavailable") for row in workers):
        check["new_workers_if_each_assigned"] = sum(row["job"] != stock for row in workers)
    check["options"] = assignment_options(view, allocation, stock, reserved, blocked_farm=blocked_farm)
    return check


def refresh_assignment_options(actions, turn, view, allocation, commands):
    """Keep the original comparison, but show fresh options in the following decision only."""
    for action in actions:
        check = action.pop("staffing_check", None)
        if not check or action["turn"] != turn - 1:
            continue
        reserved = [order for order in commands if order.get("turn") == action["turn"]
                    and order.get("code") in ACCEPTED_CODES]
        options = assignment_options(view, allocation, check["resource"], reserved)
        action["staffing_check"] = dict(check, options=options)
