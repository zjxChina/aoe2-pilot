"""Compare current resource assignments with known needs and available jobs."""

from ..actions.building_space import finished_dropoffs
from ..bridge.xs_bridge import ACCEPTED_CODES, LABELS, STOCK_BY_SOURCE, available_worker, idle
from .workforce import worker_resource


def staffing_candidates(entities):
    available = {ident: row for ident, row in entities.items() if available_worker(row, reassign=True)}
    idle_ids = {ident for ident, row in available.items() if idle(row)}
    return idle_ids, available.keys() - idle_ids


def assigned_workers(allocation):
    """Use the same definition of assigned work for the plan and its next observation."""
    assigned = {}
    for stock, work in allocation["resources"].items():
        depleted = work.get("worker_source_status", {}).get("target_depleted", ())
        assigned[stock] = sorted(set(work["worker_ids"]).difference(depleted))
    return assigned


def jobs_for_gap(allocation, stock):
    """Reuse the filtered job list. Wood purchasing power does not guarantee build space."""
    staffing = allocation["staffing"]
    options = dict(gather_targets=staffing["current_gather_targets"][stock])
    if not options["gather_targets"]:
        sites = allocation.get("resource_report", {}).get(stock, {}).get("sites", ())
        if sites:
            current = current_options(allocation, stock)
            options.update({key: current[key] for key in ("recheck_actions", "vision_actions") if current.get(key)})
    if stock != "food":
        return options
    farms = staffing.get("farm_jobs", {})
    openings = villager_job_options(allocation)
    options["open_farm_ids"] = openings["open_farm_ids"]
    if farm := farms.get("new_farm"):
        budget = dict(farm)
        if farm.get("wood_cost", 0) > 0:
            budget["affordable_by_wood"] = int(farm["wood"] // farm["wood_cost"])
        options["new_farm"] = budget
    if options["open_farm_ids"] or openings["farm_builds"]:
        options["farm_candidates"] = farms.get("staffing_choices", {})
    if rechecks := farms.get("open_farms_to_recheck"):
        options["open_farms_to_recheck"] = rechecks
    return options


def staffing_plan_context(plan, workforce, allocation, targets):
    """Compare absolute targets with observed assignments, independently of spending gaps."""
    _, reassignable = staffing_candidates(targets)
    workers = assigned_workers(allocation)
    rows = {}
    for stock, target in plan["targets"].items():
        work = allocation["resources"][stock]
        sources = work["worker_source_status"]
        depleted = sources.get("target_depleted", ())
        assigned = len(workers[stock])
        row = dict(target=target, assigned=assigned, gap=target - assigned)
        if depleted:
            row["depleted_excluded"] = depleted
        if uncertain := sources.get("source_unconfirmed"):
            row["source_unconfirmed"] = len(uncertain)
        if assigned > target:
            row["reassignable_ids"] = sorted(reassignable.intersection(workers[stock]))
        if assigned < target and stock in allocation["staffing"]["current_gather_targets"]:
            row["jobs"] = jobs_for_gap(allocation, stock)
        rows[stock] = row
    return dict(set_turn=plan["set_turn"], target_total=sum(plan["targets"].values()),
                villagers_present=workforce["total"], idle_ids=workforce["idle_ids"],
                other_or_unknown=workforce["other_or_unknown"],
                pending_births_at_least=allocation["staffing"]["pending_births_at_least"], resources=rows)


def observed_farm_change(order, actor, previous, prior_jobs, jobs):
    """Attribute a farm switch to its worker, never to a coincident global head-count change."""
    ident = order["target"]
    old = prior_jobs.get(actor, {})
    # A reassignment may have been issued several seconds after the decision snapshot.
    prior = next((job for job in (order.get("work_reassignment") or {}).get("previous_jobs", ())
                  if job.get("worker") == actor), None)
    if prior:
        before = worker_resource(None, prior)
        source = prior.get("source_id") if prior.get("kind") == "farm" else None
    else:
        before = old.get("resource", "idle" if actor in previous.get("idle_ids", ()) else "unknown")
        source = old.get("previous_source") if old.get("source_kind") == "farm" else None
        assigned = previous.get("assigned_workers", {})
        if before in assigned and actor not in assigned[before]:
            before = "target_depleted"
    job = jobs.get(actor, {})
    result = dict(worker=actor, farm=f"P{ident}", previous_job=before)
    if order.get("action_id"):
        result["action_id"] = order["action_id"]
    if source is not None:
        result["previous_farm"] = f"P{source}"
    if (job.get("source_id") != ident or job.get("kind") != "farm"
            or job.get("source_status") != "farm_target_confirmed" or job.get("source_unconfirmed")):
        result["state"] = "target_unconfirmed"
    elif source is not None:
        result["state"] = "farm_switch" if source != ident else "same_farm"
    elif before == "food":
        result["state"] = "food_source_change"
    elif before == "unknown":
        result["state"] = "previous_job_unknown"
    else:
        result["state"] = "new_food_worker"
    return result


def staffing_change(previous, prior_jobs, allocation, jobs, commands, turn, plan):
    """Report observation-to-observation net change independently of order acceptance."""
    if not previous or previous["turn"] >= turn:
        return None
    before = previous.get("assigned_workers", {})
    relevant = set(plan["targets"]) if plan else set()
    farms = []
    for order in commands:
        if (not previous["turn"] <= order.get("turn", -1) < turn or order.get("queue")
                or order.get("action") != "gather" or order.get("code") not in ACCEPTED_CODES):
            continue
        resource = order.get("resource")
        relevant.add(STOCK_BY_SOURCE.get(resource, resource))
        if resource == "farm":
            farms.extend(observed_farm_change(order, actor, previous, prior_jobs, jobs) for actor in order["actors"])
    if not relevant:
        return None
    changes = {}
    for stock, workers in assigned_workers(allocation).items():
        if stock not in before:
            continue
        old = before[stock]
        if stock not in relevant and old == workers:
            continue
        row = dict(before=len(old), now=len(workers), net=len(workers) - len(old))
        if joined := sorted(set(workers).difference(old)):
            row["joined_ids"] = joined
        if left := sorted(set(old).difference(workers)):
            row["left_ids"] = left
        changes[stock] = row
    if changes or farms:
        return dict(since_turn=previous["turn"], resources=changes, **({"farm_orders": farms} if farms else {}))
    return None


def staffing_balance_context(snapshot, allocation, targets):
    """Include existing jobs while there is a gap, regardless of recent orders."""
    shortages, coverage = staffing_resource_comparison(snapshot, allocation)
    resources = allocation["resources"]
    staffed = {stock: facts for stock, facts in coverage.items() if resources[stock]["worker_ids"]}
    if not staffed:
        return None

    idle_ids, reassignable = staffing_candidates(targets)
    comparison = allocation["comparison"]
    covered = {}
    for stock, facts in staffed.items():
        pending_costs = comparison["resources"][stock].get("orders_without_confirmed_cost")
        covered[stock] = dict(
            coverage=facts, reassign_worker_ids=sorted(reassignable.intersection(resources[stock]["worker_ids"])),
            **({"orders_without_confirmed_cost": pending_costs} if pending_costs else {}))

    gaps = shortage_options(allocation, shortages)
    if "food" in shortages:
        staffing = allocation["staffing"]
        food_gap = next(row for row in gaps if row["resource"] == "food")
        rejected = set(resources["food"].get("recently_rejected_targets", ()))
        food_gap.update(open_farm_ids=[tag for tag in staffing.get("open_farm_ids", ()) if tag not in rejected],
                        **farm_build_options(staffing))
    return dict(worker_counts={stock: row["workers"] for stock, row in resources.items()},
                idle_worker_ids=sorted(idle_ids), covered_resources=covered, shortages=gaps)


def staffing_resource_comparison(snapshot, allocation):
    """Use the same unpaid plan costs and stockpile targets for both staffing reviews."""
    resources = allocation.get("comparison", {}).get("resources", {})
    shortages = {stock: (row, gap) for stock, row in resources.items()
                 if (gap := max(row.get("known_plan_shortfall") or 0, row.get("stockpile_shortfall") or 0)) > 0}
    covered = {stock: coverage for stock, row in resources.items()
               if shortages and stock not in shortages and (coverage := covered_costs(row))}
    if "food" in shortages and not allocation["staffing"].get("open_farm_ids"):
        farm = farm_construction(snapshot)
        if farm["unlocked"] and farm["dropoffs"] and farm["wood"] < farm["wood_cost"]:
            covered.pop("wood", None)
    return shortages, covered


def shortage_options(allocation, shortages):
    return [dict(resource=stock, stock=row["stock"], shortfall=gap, **current_options(allocation, stock),
                 **{key: row[key] for key in ("known_plan_cost", "stockpile_target") if key in row})
            for stock, (row, gap) in shortages.items()]


def covered_costs(row):
    costs = {key: row[key] for key in ("known_plan_cost", "stockpile_target")
             if (row.get(key) or 0) > 0}
    stock = row.get("stock")
    if stock is not None and costs and stock >= max(costs.values()):
        return dict(stock=stock, **costs)
    if stock is not None and stock > 0 and not costs and not row.get("orders_without_confirmed_cost"):
        return dict(stock=stock, demand="not_observed")
    return None


def current_options(allocation, stock):
    row = allocation["resources"][stock]
    rejected = set(row.get("recently_rejected_targets", ()))
    targets = list(dict.fromkeys(target for target in row["current_targets"] if target not in rejected))
    sites = allocation["resource_report"][stock]["sites"]
    vision = [site["scout_action"] for site in sites if site.get("scout_action")][:2]
    rechecks = [site["camera_action"] for site in sites if site.get("camera_action") and not site.get("scout_action")][:2]
    return dict(workers_now=row["workers"], current_target_count=len(targets), current_target_examples=targets[:3],
                recheck_actions=rechecks, **({"vision_actions": vision} if vision else {}))


def preparation_context(allocation, planned_costs, *, item, costs, unknown_current_costs=()):
    """Show later expenses alongside their job options, outside the current budget."""
    resources = {}
    for stock, cost in costs.items():
        amount = allocation["resources"][stock]["stock"]
        available = (None if amount is None or stock in unknown_current_costs
                     else max(0, amount - planned_costs.get(stock, 0)))
        gap = None if available is None else max(0, cost - available)
        resources[stock] = dict(cost=cost, stock_after_current_costs=available, shortfall_after_current_costs=gap,
                                **(current_options(allocation, stock) if gap != 0 else {}))
    return dict(item=item, resources=resources)


def farm_construction(snapshot):
    cost = snapshot.building_cost("farm")
    dropoffs = [f"{LABELS[row['kind']]}{row['id']}" for row in finished_dropoffs(snapshot, "food")]
    return dict(unlocked=snapshot.farm_available, wood=snapshot.wood, wood_cost=cost, dropoffs=dropoffs,
                can_attempt=snapshot.farm_available is True and snapshot.wood >= cost and bool(dropoffs))


def farm_build_options(staffing):
    farm = staffing.get("farm_jobs", {}).get("new_farm", {})
    sites = farm.get("dropoff_sites", ())
    return dict(farm_builds=[dict(action="build", building="farm", site=site) for site in sites],
                **({"farm_wood_cost": farm["wood_cost"]} if sites else {}))


def villager_job_options(allocation):
    """Use the currently actionable jobs already offered by the staffing observation."""
    staffing = allocation["staffing"]
    rejected = set(allocation["resources"]["food"].get("recently_rejected_targets", ()))
    return dict(gather_targets=staffing["current_gather_targets"],
                open_farm_ids=[tag for tag in staffing["open_farm_ids"] if tag not in rejected],
                **farm_build_options(staffing))
