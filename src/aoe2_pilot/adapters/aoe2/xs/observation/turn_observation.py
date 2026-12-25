"""Capture-derived observations, model prompt data and turn screenshots."""

from dataclasses import dataclass
from math import dist
from time import perf_counter

from PIL.Image import Image, Quantize

from .action_evidence import action_records, observed_action_feedback
from .dispatch_review import refresh_assignment_options
from .construction import foundation_observation
from ..actions.unit_orders import active_livestock_routes, military_observation
from .economy_knowledge import cards_for_context, select_economy_cards
from .farm_work import farm_assignments
from ..trials.army_goal import army_progress
from ..trials.feudal_goal import (
    age_research_costs, feudal_prompt, feudal_queue_feedback, prerequisite_building_progress, prerequisite_stage,
)
from ..trials.task_mode import decision_tasks, task_progress, task_stockpile_targets
from .food_tradeoffs import food_tradeoff_context, livestock_return_options
from .food_transition import food_context, food_continuity, food_status
from .game_observation import build_observation, camera_result, camera_steps, encoded_image
from .game_observation import map_point_visible, mark_failed_placements, mark_site, resource_search_context
from .game_observation import owned_building_status, visible_resource_stats
from ..actions.build_site import farm_camera_action, farm_search_options, occupied_tiles
from ..actions.building_space import delivery_occupancy, edge_tiles, finished_dropoffs, footprint_bounds, nearby_dropoffs
from ..actions.economic_research import economic_research_options
from ..actions.map_action_checks import local_activity, resource_options
from ..actions.train_queue import cancellation_target
from ..trials.placement_feedback import placement_history, summarize_placements
from ..trials.records import append
from .production import (
    population_room_after_pending_births, town_center_production, villager_tasks_covered,
)
from .production_queue import production_queues
from .production_rally import production_rallies
from .resource_ledger import food_budget, planned_building_budget, resource_comparison, resource_ledger
from .resource_report import dropoff_comparisons, dropoff_focus, mining_survey_feedback, referenced_site
from .resource_report import resource_report, scout_site_view
from .resource_sites import update_resource_rechecks
from .pending_item import OPEN_STATUSES, keep_food_recovery_work, pending_item_view, pending_sites
from .staffing_balance import (
    preparation_context, staffing_balance_context, staffing_change, staffing_plan_context, villager_job_options,
)
from .task_build_feedback import attach_build_feedback
from .task_observation import task_turn_context
from .work_area import WORK_AREAS, resource_work_area, summarize_work_areas
from .work_continuity import (
    build_work_reassignment, farm_queued_followup, farm_staffing_choices, food_handoffs, observed_reassignment, queued_gather_requests,
    recent_resource_reassignments, recent_worker_queue_requests,
)
from .workforce import dispatch_descriptions, recent_dispatch, resource_allocation, staffing_context
from .workforce import work_source_status, worker_jobs, workforce_context
from ..bridge.xs_bridge import BUILDINGS, LABELS, RESOURCES, Snapshot, available_worker


ECONOMY_WINDOW_GAME_S = 30


@dataclass
class TurnObservation:
    snapshot: Snapshot
    image: Image
    capture_size: tuple[int, int]
    annotated: Image
    targets: dict
    descriptions: list
    look_options: dict
    last_camera: dict | None
    farm_states: dict
    production: dict
    foundations: list
    worker_jobs: dict


@dataclass
class FeudalObservation:
    workforce: dict
    food: dict
    economy: dict
    allocation: dict
    budget: dict | None
    research_queue: dict | None
    production: dict
    farm_targets: tuple[str, ...]
    placements: list
    construction: list
    food_status: dict
    view_activity: dict
    survey_sites: list
    work_areas: dict


def observe_turn(observed, image, samples, initial, commands, *, feudal_trial, map_actions):
    capture_size = image.size
    previous = next((item for item in reversed(samples) if 0 < observed.game_s - item.game_s <= 5), None)
    farms = farm_assignments(observed, previous) if feudal_trial else None
    annotated, targets, descriptions = build_observation(observed, image, initial, map_actions=map_actions,
                                                         farms=farms)
    jobs = worker_jobs(observed, samples, farms or {}, previous_view=previous)
    for row in descriptions:
        if row["kind"] == "worker" and row["id"] in jobs:
            row["current_job"] = jobs[row["id"]]
        if row["kind"] == "farm" and farms is not None:
            farms[row["id"]]["on_screen"] = row["on_screen"]
    look_options = camera_steps(observed, capture_size) if map_actions else {}
    last_camera = camera_result(observed, commands) if map_actions else None
    foundations = foundation_observation(observed, kinds=None if feudal_trial else BUILDINGS) if map_actions else []
    return TurnObservation(observed, image, capture_size, annotated, targets, descriptions,
                           look_options, last_camera, farms or {}, town_center_production(observed, samples, commands),
                           foundations, jobs)


def farm_job_context(view, staffing, construction, commands, samples, queue_requests=()):
    """Describe confirmed openings separately from unfinished work and possible new farms."""
    snapshot = view.snapshot
    jobs = dict(under_construction=[f"P{ident}" for ident, state in sorted(view.farm_states.items())
                                    if state["state"] == "under_construction"],
                pending_foundations=sum(row["building"] == "farm" and row["state"] == "sent_pending"
                                        for row in construction))
    offscreen_open = (snapshot.entities[ident] for ident, state in view.farm_states.items()
                      if state["state"] == "open" and state.get("on_screen") is False)
    if rechecks := farm_view_options(view, offscreen_open):
        jobs["open_farms_to_recheck"] = rechecks
    recent_builds = sorted((row for row in construction if row["building"] == "farm"),
                           key=lambda row: row["last_sent_game_s"], reverse=True)
    if recent_builds:
        orders = {order["sequence"]: order for order in commands
                  if order["action"] == "build" and order["building"] == "farm" and "sequence" in order}
        food_workers = staffing["resource_balance"]["food"]["workers"]
        evidence = []
        for row in recent_builds[:3]:
            entry = {key: row[key] for key in ("point", "state", "last_sent_game_s", "action_id",
                                               "structure_id", "known_obstacles")
                     if key in row}
            if farm := view.farm_states.get(row.get("structure_id")):
                entry.update(assignment=farm["state"], assigned_worker_ids=farm["workers"],
                             possible_worker_ids=farm["possible_workers"])
            if order := orders.get(row.get("sequence")):
                entry["builder_id"] = order["actors"][0]
                if review := build_work_reassignment(order, samples):
                    entry["work_reassignment"] = observed_reassignment(review, view.farm_states, food_workers=food_workers)
                if followup := farm_queued_followup(order, queue_requests, entry):
                    entry["queued_followup"] = followup
            evidence.append(entry)
        jobs["recent_builds"] = evidence
    workers = {actor: row for actor, row in view.targets.items() if available_worker(row, reassign=True)}
    open_farms = staffing["open_farm_ids"]
    if snapshot.farm_available is True or not (open_farms or staffing["current_gather_targets"]["food"]):
        cost = snapshot.building_cost("farm")
        build = dict(unlocked=snapshot.farm_available, wood=snapshot.wood, wood_cost=cost, dropoff_sites=[])
        jobs["new_farm"] = build
        if build["unlocked"] is True and build["wood"] >= cost and workers:
            occupied = occupied_tiles(snapshot, construction)
            options = farm_search_options(view.targets, snapshot, view.capture_size, occupied)
            build["dropoff_sites"] = [f"{LABELS[view.targets[option['site']]['kind']]}{option['site']}" for option in options]
            if not options and (rechecks := farm_view_options(view, finished_dropoffs(snapshot, "food"))):
                build["sites_to_recheck"] = rechecks
    if workers and (open_farms or jobs.get("new_farm", {}).get("dropoff_sites")):
        jobs["staffing_choices"] = farm_staffing_choices(workers, view.worker_jobs)
    return jobs


def farm_view_options(view, rows):
    """Give a route to known off-screen farm jobs or drop-offs for a fresh check."""
    options = []
    for row in rows:
        point = row["position"][:2]
        if map_point_visible(point, view.snapshot, view.capture_size):
            continue
        camera = farm_camera_action(view.snapshot, point, row)
        target = view.targets.get(camera["target"]) if camera else None
        distance = dist(point, view.snapshot.camera[:2])
        if target is None or dist(point, target["position"][:2]) >= distance:
            direction = min(view.look_options, key=lambda name: dist(point, view.look_options[name]), default=None)
            if direction is None or dist(point, view.look_options[direction]) >= distance:
                continue
            camera = dict(action="camera", direction=direction)
        options.append(dict(site=f"{LABELS[row['kind']]}{row['id']}", camera_action=camera))
    return options[:3]


def livestock_food_options(view):
    """Relate each movable food source to a confirmed food drop-off."""
    snapshot = view.snapshot
    herd = [dict(id=ident, tile=row["position"][:2], food=row["food"])
            for ident, row in snapshot.owned_livestock.items()]
    if not herd:
        return {}
    occupied = delivery_occupancy(snapshot)
    dropoffs = [row for row in finished_dropoffs(snapshot, "food")
                if edge_tiles(footprint_bounds(row["position"], row["kind"])) - occupied]
    destinations = []
    for row in dropoffs:
        tile = row["position"][:2]
        option = dict(tag=f"{LABELS[row['kind']]}{row['id']}", tile=tile,
                      on_screen=map_point_visible(tile, snapshot, view.capture_size))
        if not option["on_screen"] and (camera := farm_camera_action(snapshot, tile, row)):
            option["camera_action"] = camera
        destinations.append(option)
    for sheep in herd:
        nearby = nearby_dropoffs(sheep["tile"], dropoffs, occupied)
        if nearby:
            nearest = nearby[0]
            sheep.update(nearest_dropoff=f"{LABELS[nearest['kind']]}{nearest['id']}", straight_tiles=nearest["straight_tiles"])
    return dict(owned_livestock=herd, livestock_dropoffs=destinations)


def describe_feudal_turn(view, samples, commands, action_failures, previous_work_areas,
                         pending_site_review, *, post_feudal, action_feedback=(), castle_trial=False):
    observed = view.snapshot
    descriptions = view.descriptions
    annotated, capture_size = view.annotated, view.capture_size
    look_options = view.look_options
    workforce = workforce_context(observed, samples, jobs=view.worker_jobs)
    economy = resource_ledger(observed, samples, commands)
    rejected_targets = {failure["target"] for failure in (*action_failures, *action_feedback)
                        if failure["action"] == "gather"
                        and (failure.get("status") == "game_rejected" or failure.get("receipt_status") == "rejected")
                        and not (failure.get("applied_parameters") or {}).get("queue")
                        and 0 <= observed.game_s - failure["game_s"] <= 30
                        and not any(order["action"] == "gather" and order["target"] == failure["target"]
                                    and order["game_s"] >= failure["game_s"] for order in commands)}
    recent = resource_ledger(observed, samples, commands, window_game_s=ECONOMY_WINDOW_GAME_S)
    allocation = resource_allocation(workforce, recent, descriptions, rejected_targets=rejected_targets)
    for resource, balance in allocation["resources"].items():
        balance["worker_source_status"] = work_source_status(view.worker_jobs, balance["worker_ids"])
        transactions = recent["resources"][resource]
        balance["income_by_source"] = transactions["income_by_source"]
        if transactions["orders_without_confirmed_cost"]:
            balance["orders_without_confirmed_cost"] = transactions["orders_without_confirmed_cost"]
    food_targets = set(allocation["resources"]["food"]["current_targets"])
    farm_targets = tuple(row["tag"] for row in descriptions if row["kind"] == "farm" and row["tag"] in food_targets)
    food = food_context(observed, samples, commands,
                        (row["id"] for row in descriptions if row["tag"] in food_targets),
                        camera_steps=look_options)
    dispatch = recent_dispatch(observed, samples, commands, window_game_s=ECONOMY_WINDOW_GAME_S)
    if dispatch is not None:
        allocation["recent_gather_order"] = dispatch
    if queued := queued_gather_requests(observed, commands):
        allocation["queued_gather_requests"] = queued
    if queue_requests := recent_worker_queue_requests(observed, commands):
        allocation["recent_worker_queue_requests"] = queue_requests
    castle_phase = castle_trial and observed.age >= 1
    budget = None if post_feudal or castle_phase else food_budget(observed, economy, observed.upgrade_food)
    research_queue = None if post_feudal else feudal_queue_feedback(observed, samples, commands, castle=castle_phase)
    production = dict(view.production)
    if (target := cancellation_target(view.image, production)) is not None:
        production["cancel_villager_target"] = target
    construction = placement_history(observed, samples, commands)
    production["houses_pending_foundation"] = sum(site["building"] == "house" and site["state"] == "sent_pending"
                                                   for site in construction)
    placements = summarize_placements(construction)
    view_activity = local_activity(observed, observed.camera[:2])
    mark_failed_placements(annotated, observed, placements)
    survey_sites = []
    work_areas = {}
    for resource in WORK_AREAS:
        area = resource_work_area(observed, samples, view.targets.keys(), previous_work_areas.get(resource),
                                  resource=resource, camera_steps=look_options)
        if area is not None:
            work_areas[resource] = previous_work_areas[resource] = area
            survey_sites.append(area)
            if area.get("other_area"):
                survey_sites.append(area["other_area"])
    if work_areas:
        allocation["work_areas"] = summarize_work_areas(work_areas)
    reports = resource_report(observed, samples, view.targets.keys(), descriptions, food, farm_targets,
                              work_areas, look_options)
    update_resource_rechecks(view, reports, commands)
    if berry_review := food.get("scout_berry_review"):
        site = referenced_site(reports["food"]["sites"], berry_review["site"])
        if site:
            berry_review["site"] = site["site"]
        if berry_review["state"] == "no_current_target" and (
                scouting := scout_site_view(view, berry_review["tile"], commands, allow_idle_worker=True)):
            berry_review.update(scouting)
            if site and not site["current_target_count"]:
                site.update(scouting)
    allocation["resource_report"] = reports
    allocation["staffing"] = staffing_context(workforce, production, allocation, farm_targets)
    allocation["staffing"]["farm_jobs"] = farm_job_context(view, allocation["staffing"], construction, commands, samples,
                                                          queue_requests)
    food["continuity"] = food_continuity(observed, descriptions, open_farms=farm_targets,
                                         rejected_targets=allocation["resources"]["food"].get("recently_rejected_targets", ()))
    if handoffs := food_handoffs(observed, samples, commands, construction):
        food["continuity"]["food_handoffs"] = handoffs
    if livestock := livestock_food_options(view):
        farms = allocation["staffing"]["farm_jobs"].get("new_farm") or {}
        food["continuity"].update(livestock, new_farm_sites=farms.get("dropoff_sites", []))
    if depleted := food["food_choices"]["confirmed_depleted"]:
        food["continuity"]["confirmed_recently_depleted"] = depleted
    survey_sites.extend(site for report in reports.values() for site in report["sites"])
    if pending_site_review and map_point_visible(pending_site_review["point"], observed, capture_size):
        mark_site(annotated, observed, pending_site_review["point"], pending_site_review["building"])
    return FeudalObservation(workforce, food, economy, allocation, budget, research_queue, production, farm_targets,
                             placements, construction, food_status(food, allocation), view_activity,
                             survey_sites, work_areas)


def prepare_model_images(view, evidence, output, *, feudal_trial, building_trial, map_actions,
                         post_feudal, turn, first_turn, timings=None):
    observed, image, annotated = view.snapshot, view.image, view.annotated
    if feudal_trial and observed.feudal_state == 2 and evidence.get("research_started_s") is not None:
        elapsed = observed.game_s - evidence["research_started_s"]
        milestone = min(2, elapsed // 45)
        milestone_path = output / f"research-{milestone}.jpg"
        if not milestone_path.exists():
            image.save(milestone_path, quality=87)
    if building_trial:
        for kind, proof in evidence["buildings"].items():
            if proof["completed_s"] is not None:
                milestone = "deposit" if proof["deposit"] else "completed"
            elif proof["foundation"]:
                milestone = "foundation"
            else:
                continue
            milestone_path = output / f"{kind}-{milestone}.jpg"
            if not milestone_path.exists():
                image.save(milestone_path, quality=84)
    started = perf_counter()
    for model_image in (image, annotated):
        model_image.thumbnail((1200, 700))
    resized = perf_counter()
    raw, marked = image, annotated
    if map_actions:
        raw = image.quantize(256, method=Quantize.FASTOCTREE)
        marked = annotated.quantize(256, method=Quantize.FASTOCTREE)
    paletted = perf_counter()
    raw_image, id_image = encoded_image(raw, "PNG"), encoded_image(marked, "PNG")
    if timings is not None:
        timings.update(resize_ms=round((resized - started) * 1000, 1),
                       palette_ms=round((paletted - resized) * 1000, 1),
                       png_ms=round((perf_counter() - paletted) * 1000, 1))
    if turn == 1:
        image.save(output / "start.jpg", quality=85)
        annotated.save(output / "grounding.jpg", quality=85)
    elif post_feudal and turn == first_turn:
        image.save(output / "post-feudal-start.jpg", quality=85)
    return raw_image, id_image


def economy_decision_context(view, context, samples, commands, *, research_costs, building_budget, stockpile_targets=None,
                             preparation=None, action_feedback=(), decision_reasons=(), staffing_review=None, turn,
                             linked=(), rallies=()):
    """Use the same receipts, expense comparison and staffing review for either goal entry point."""
    planned_costs = dict(research_costs)
    if building_budget:
        planned_costs["wood"] = building_budget["total_wood"]
    comparison = resource_comparison(context.economy, context.allocation, planned_costs,
                                     stockpile_targets=stockpile_targets)
    if staffing_review is not None and staffing_review.staffing_plan is not None:
        plan = staffing_plan_context(staffing_review.staffing_plan, context.workforce, context.allocation, view.targets)
        comparison = dict(staffing_plan=plan, **comparison)
    if staffing_review is not None:
        change = staffing_change(staffing_review.previous, staffing_review.jobs, context.allocation, view.worker_jobs,
                                 commands, turn, staffing_review.staffing_plan)
        if change:
            comparison["staffing_change"] = change
    if preparation is not None:
        comparison["preparation"] = preparation_context(context.allocation, planned_costs, **preparation)
    allocation = dict(context.allocation, comparison=comparison)
    feedback = observed_action_feedback(view, context, commands, action_feedback, samples=samples, linked=linked)
    actions = action_records(commands, feedback, decision_reasons, linked=linked, construction=context.construction,
                             game_s=view.snapshot.game_s)
    refresh_assignment_options(actions, turn, view, allocation, commands)
    review = (staffing_review.observe(view.snapshot, allocation, context.production, actions, turn=turn, samples=samples,
                                      jobs=view.worker_jobs, rallies=rallies, foundations=view.foundations)
              if staffing_review is not None else {})
    if staffing_review is not None and (recovery := staffing_review.food_recovery_options(
            allocation, view.targets, snapshot=view.snapshot, worker_states=view.worker_jobs)):
        allocation["food_recovery_options"] = recovery
    if balance := staffing_balance_context(view.snapshot, allocation, view.targets):
        allocation["staffing_balance"] = balance
    return allocation, feedback, actions, review


def food_decision_facts(snapshot, context):
    """Assemble the current economy readings used by review conditions and the food card."""
    continuity = context.food["continuity"]
    current_work = {}
    for target, job in continuity["current_work"].items():
        source = current_work.setdefault(job["kind"], dict(workers=0, possible_workers=0, remaining_by_target={}))
        source["workers"] += len(job["worker_ids"])
        source["possible_workers"] += len(job.get("possible_worker_ids", ()))
        source["remaining_by_target"][target] = job["remaining"]

    balances = context.allocation["resources"]
    food, wood = balances["food"], balances["wood"]
    staffing = context.allocation["staffing"]
    farm_jobs = staffing["farm_jobs"]
    new_farm = farm_jobs.get("new_farm", {})
    cost = snapshot.building_cost("farm")
    after_farm = snapshot.wood - cost
    farm = dict(unlocked=snapshot.farm_available, wood_cost=cost, wood_shortfall=max(0, -after_farm),
                wood_after_one_if_built=after_farm if after_farm >= 0 else None,
                dropoff_sites=new_farm.get("dropoff_sites", []), open_farms=continuity["open_farms"],
                under_construction=farm_jobs["under_construction"], pending_foundations=farm_jobs["pending_foundations"])
    if new_farm.get("sites_to_recheck"):
        farm["sites_to_recheck"] = new_farm["sites_to_recheck"]

    return dict(
        game_s=snapshot.game_s, window_game_s=context.allocation["window_game_s"],
        food=dict(stock=food["stock"], workers=food["workers"], current_work_by_source=current_work,
                  observed_income_by_source=food["income_by_source"], observed_spending=food["spending_seen"]),
        wood=dict(stock=snapshot.wood, workers=wood["workers"], observed_income=wood["income_seen"]),
        gold={key: balances["gold"][key] for key in ("stock", "workers")},
        stone={key: balances["stone"][key] for key in ("stock", "workers")},
        farm=farm, idle_worker_ids=staffing["idle_ids"], pending_births_at_least=staffing["pending_births_at_least"],
        housing=dict(population_room=staffing["population_room"], house_wood_cost=snapshot.building_cost("house"),
                     population_room_after_pending_births=population_room_after_pending_births(context.production)),
    )


def prepare_opening_prompt(view, context, evidence, commands, previous_error, *,
                           action_failures, auto_scout_result, resource_views,
                           pending_site_review, last_model_choice, post_feudal, log, turn,
                           knowledge_plan=None, action_feedback=(), decision_reasons=(), pending_items=None,
                           pending_reviews=None, pending_feedback=(), site_review_updates=(), samples=(), castle_trial=False,
                           army_trial=False, staffing_review=None, task_profile=None, task_panel=None,
                           task_green_marks=None, food_facts=None, build_feedback=None):
    """Build the shared observation and objective progress for either source of tasks."""
    observed, capture_size = view.snapshot, view.capture_size
    descriptions, look_options, last_camera = view.descriptions, view.look_options, view.last_camera
    pending_items = {} if pending_items is None else pending_items
    villager_target = max((target for item in pending_items.values() if item["status"] in OPEN_STATUSES
                           and (task_profile is not None or "villagers" not in item.get("objectives", {}))
                           and (target := item.get("planned_villager_target")) is not None), default=None)

    profile, panel = decision_tasks(task_profile, pending_items, task_panel)
    progress = task_progress(profile, observed, samples, panel=panel, jobs=view.worker_jobs) if profile is not None else None
    attach_build_feedback(profile, progress, build_feedback, view, context, samples)
    stockpile_targets = task_stockpile_targets(progress) if progress is not None else None
    resource_stats = visible_resource_stats(observed, capture_size)
    owned_buildings = owned_building_status(observed)
    research_costs, preparation = age_research_costs(observed, post_feudal=post_feudal, castle_trial=castle_trial)
    pending_reviews = pending_reviews or {}
    building_budget = planned_building_budget(observed, pending_items.values())
    linked = {link["action_id"] for item in pending_items.values() if (link := item.get("last_action"))}
    rallies = production_rallies(observed, samples, commands, production=context.production)
    previous_recovery = staffing_review.food_recovery if staffing_review is not None else None
    allocation, action_feedback, actions, review = economy_decision_context(
        view, context, samples, commands, research_costs=research_costs, building_budget=building_budget,
        stockpile_targets=stockpile_targets, preparation=preparation, action_feedback=action_feedback,
        decision_reasons=decision_reasons,
        staffing_review=staffing_review, turn=turn, linked=linked, rallies=rallies)
    recovery_review = review.get("food_recovery") or {}
    first_delivery = recovery_review.get("first_delivery")
    redirected_jobs = recovery_review.pop("redirected_jobs", ())
    if staffing_review is not None:
        recovery = previous_recovery if first_delivery else staffing_review.food_recovery
        pending_items = keep_food_recovery_work(pending_items, recovery, first_delivery=first_delivery)
    rally_context = {"production_rallies": rallies} if rallies else {}
    if any(row["kind"] == "town_center" for row in rallies):
        rally_context["available_villager_jobs"] = villager_job_options(allocation)
    if rally_checks := review.pop("rally_recheck", None):
        rally_context["rally_recheck"] = rally_checks
    opening_context, task_state = task_turn_context(
        profile, observed, samples, production=context.production, foundations=view.foundations,
        panel=panel, green_strikes=task_green_marks, planned_villager_target=villager_target,
        progress=progress, rally_context=rally_context)
    training_progress = task_state.get("task_training_progress", {})
    action_summary = actions[-6:]
    report = context.allocation["resource_report"]
    if pending_site_review and pending_site_review["building"] in RESOURCES:
        options = resource_options(pending_site_review, report, snapshot=observed, placements=context.placements)
        if pending_site_review["building"] == "mill" or options != pending_site_review.get("resource_options", []):
            pending_site_review = dict(pending_site_review, resource_options=options, resource_options_game_s=observed.game_s)
    if food_facts is None:
        food_facts = food_decision_facts(observed, context)
    dropoff_resources = dropoff_focus(report, context.work_areas, pending_site_review)
    comparisons = dropoff_comparisons(report, context.work_areas, dropoff_resources,
                                      resources=allocation["resources"], research_costs=research_costs,
                                      snapshot=observed)
    mine_review = mining_survey_feedback(view, report, commands)
    search_by_action = {link["action_id"]: item["search_for"] for item in pending_items.values()
                        if "search_for" in item and (link := item.get("last_action"))}
    cards = select_economy_cards(last_model_choice, search_by_action=search_by_action,
                                 dropoff_resources=dropoff_resources,
                                 research_not_ready=not post_feudal and observed.age == 0 and observed.feudal_state == 0,
                                 castle_not_ready=castle_trial and observed.age == 1 and observed.castle_state == 0)
    stage = prerequisite_stage(observed, post_feudal=post_feudal, castle_trial=castle_trial)
    building_progress = (prerequisite_building_progress(
        stage, owned_buildings, context.construction, action_summary,
        buildable=observed.buildable_castle_buildings if stage == "castle" else None,
    ) if stage else None)
    sites = pending_sites(context)
    linked_actions = {row["action_id"]: row for row in actions if row.get("action_id") in linked}
    descriptions = dispatch_descriptions(descriptions, context.allocation)
    search = resource_search_context(observed, descriptions, look_options, resource_views, commands=commands)
    resource_views = [*search["other_recent_views"], search["current"]]
    training_covered = villager_tasks_covered(training_progress)
    item_view = [dict(details, id=ident) for ident, item in pending_items.items()
                 if (details := pending_item_view(item, sites, snapshot=observed, allocation=context.allocation,
                                                 samples=samples, review=pending_reviews.get(ident),
                                                 linked_actions=linked_actions, jobs=view.worker_jobs,
                                                 resource_search=search, training_covered=training_covered,
                                                 commands=commands, targets=view.targets)) is not None]
    camp_state = "not_built"
    if owned_buildings["completed"]["lumber_camp"]:
        camp_state = "completed"
    elif owned_buildings["under_construction"].get("lumber_camp"):
        camp_state = "under_construction"
    saved_reassignments = {work["action_id"] for item in pending_items.values()
                           if "action_id" in (work := item.get("temporary_work") or {})}
    livestock_routes = active_livestock_routes(observed, samples, commands)
    pending_moves = livestock_routes.keys()
    livestock_returns = livestock_return_options(observed, context.food["continuity"], pending_moves)
    if (recovery := review.get("food_recovery")) and (offered := recovery.pop("owned_livestock_offered_for_move", ())):
        remaining = sorted(set(offered) - pending_moves - set(livestock_returns.get("actors", ())))
        if remaining:
            recovery["owned_livestock_offered_for_move"] = remaining
    delivered_work = {item["id"]: work for item in item_view
                      if (work := item.get("temporary_work_review")) and "first_delivery" in work}
    food_prompt, food_tradeoffs = food_tradeoff_context(
        observed, food_facts, allocation, context.production, training_progress,
        remaining_trends=context.food["remaining_trends"],
        lumber_camp_state=camp_state,
        food_goal=(stockpile_targets or {}).get("food", research_costs.get("food")),
        due_items=[item for item in item_view if "review_due_since" in item],
        recent_reassignments=recent_resource_reassignments(commands, allocation["resources"], linked=saved_reassignments),
        food_area=context.work_areas.get("food"), livestock_returns=livestock_returns,
        livestock_routes=livestock_routes,
        delivered_work=delivered_work, first_delivery=first_delivery, redirected_jobs=redirected_jobs,
        planned_villager_target=villager_target,
    )
    if pending_site_review and pending_site_review["building"] == "mill":
        pending_site_review = dict(pending_site_review,
                                   current_livestock_dropoffs=food_tradeoffs["food"].get("livestock_dropoffs", []))
    shown_reviews = food_tradeoffs.get("due_review", {})
    shown_item_fields = {
        "temporary_work_review": shown_reviews.get("temporary_work_reviews", {}) | delivered_work,
        "staffing_dispatch_review": shown_reviews.get("staffing_dispatch_reviews", {}),
    }
    prompt_items = [
        {key: value for key, value in item.items() if item["id"] not in shown_item_fields.get(key, {})}
        for item in item_view
    ]
    recent_failures = list(action_failures)
    research_options = economic_research_options(observed, commands)
    ages = ("feudal", "castle") if castle_trial else ("feudal",) if not post_feudal else ()
    units = {"production_queues": production_queues(observed, context.production, research_options, commands, age_items=ages)}
    if army_trial:
        units["military"] = military_observation(observed)
        units["army_progress"] = army_progress(evidence, observed)
    elif castle_trial and observed.military_options:
        units["military_buildable"] = military_observation(observed)["buildable"]
    prompt = feudal_prompt(observed, commands, evidence, descriptions, previous_error,
                           food_transition=context.food,
                           placements=context.placements,
                           action_failures=recent_failures, action_summary=action_summary,
                           workforce=context.workforce, auto_scout_result=auto_scout_result,
                           look_options=look_options, last_camera=last_camera, resource_search=search,
                           research_queue=context.research_queue,
                           production=context.production,
                           farm_targets=context.farm_targets, view_activity=context.view_activity,
                           site_review=pending_site_review, building_budget=building_budget,
                           wood_area=context.work_areas.get("wood"), food_area=context.work_areas.get("food"),
                           mining_areas={resource: context.work_areas[resource] for resource in ("gold", "stone")
                                         if resource in context.work_areas},
                           post_feudal=post_feudal, allocation=allocation, resource_stats=resource_stats,
                           dropoff_comparisons=comparisons, pending_items=prompt_items, pending_feedback=pending_feedback,
                           mining_survey=mine_review, site_review_updates=site_review_updates,
                           staffing_review=review,
                           castle_trial=castle_trial, include_instructions=False, owned_buildings=owned_buildings,
                           building_progress=building_progress, research_options=research_options, unit_context=units,
                           foundations=view.foundations)
    append(log, dict(event="task_observation" if task_profile is not None else "food_observation",
                     turn=turn, game_s=observed.game_s, food_tradeoffs=food_tradeoffs, **task_state,
                     knowledge_cards=cards_for_context(cards, knowledge_plan), knowledge_plan=knowledge_plan,
                     dropoff_resources=sorted(dropoff_resources), dropoff_comparisons=comparisons,
                     mining_survey=mine_review,
                     food_transition=context.food, resource_ledger=context.economy, food_budget=context.budget,
                     resource_allocation=allocation, visible_resource_stats=resource_stats,
                     costs=observed.cost_context(), owned_buildings=owned_buildings,
                     **({f"{stage}_prerequisite_progress": building_progress} if stage else {}),
                     recent_build_sites=context.placements, recent_action_failures=recent_failures,
                     recent_action_feedback=action_feedback, action_summary=action_summary, pending_items=item_view,
                     pending_feedback=pending_feedback,
                     workforce=context.workforce,
                     auto_scout_result=auto_scout_result, camera_steps=look_options, last_camera=last_camera,
                     resource_search=search, research_queue=context.research_queue,
                     **({"economic_research": research_options} if research_options else {}),
                     owned_livestock=context.food["continuity"].get("owned_livestock", []),
                     **units, **rally_context,
                     town_center_production=context.production, farm_targets=context.farm_targets, foundations=view.foundations,
                     view_activity=context.view_activity,
                     site_review=pending_site_review, site_review_updates=site_review_updates,
                     food_status=context.food_status,
                     **({"staffing_review": review} if review else {}),
                     **({"staffing_review_state": staffing_review.state()} if staffing_review is not None else {}),
                     **{f"{resource}_area": context.work_areas.get(resource) for resource in WORK_AREAS}))
    return opening_context + food_prompt + prompt, resource_views, cards, pending_items
