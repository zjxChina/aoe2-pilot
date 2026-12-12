"""Compare current resource assignments with known needs and available jobs."""

from ..actions.building_space import finished_dropoffs
from ..bridge.xs_bridge import LABELS, available_worker, idle


def staffing_candidates(entities):
    available = {ident: row for ident, row in entities.items() if available_worker(row, reassign=True)}
    idle_ids = {ident for ident, row in available.items() if idle(row)}
    return idle_ids, available.keys() - idle_ids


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
