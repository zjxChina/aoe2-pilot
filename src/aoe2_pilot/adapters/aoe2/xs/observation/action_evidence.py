"""Facts at the action boundary and later observations linked to its receipt."""

from itertools import chain
from math import dist

from ..actions.action_feedback import action_outcome, unsent_actors
from ..actions.action_protocol import entity_reference
from ..actions.economic_research import research_state
from ..actions.unit_orders import GROUP_MOVES, group_movement, worker_stop_result
from ..bridge.xs_bridge import FEUDAL_BUILDINGS, LABELS, MAX_GATHER_ACTORS, STOCK_BY_SOURCE, TECH_STATES
from ..trials.castle_goal import castle_building_status
from ..trials.army_goal import training_births
from ..trials.build_evidence import complete, construction_workers, unfinished_building
from .game_observation import RESOURCE_QUANTITY
from .production import town_center_targets, training_observation
from .production_rally import rally_evidence
from .resource_report import referenced_site
from .resource_sites import RESOURCE_RECOVERY_FIELDS, find_resource_site, site_recheck, site_targets
from .work_area import WORK_AREA_TILES
from .work_continuity import build_work_reassignment, observed_reassignment


def compact_observed_effect(effect):
    if effect.get("state") == "sent_pending":
        return {}
    return {key: effect[key] for key in (
        "state", "game_s", "workers_matching_target", "structure_id", "delivery",
        "site_destination", "accepted_pending_birth_at_least", "player_births_since_last_training_receipt",
        "arrived_ids", "moved_ids", "unavailable_ids", "new_unit", "new_units", "matched", "game_readback",
        "readback_game_s", "new_units_at_rally", "stopped_ids",
    ) if key in effect}


def action_records(commands, feedback, reasons=(), *, limit=6, linked=(), construction=(), game_s=None):
    """Join recent records and the exact actions referenced by open items."""
    rows = {}
    by_turn = {}
    prior = (order for order in commands[:-limit] if order.get("action_id") in linked)
    for order in chain(prior, commands[-limit:]):
        sequence, turn = order.get("sequence"), order.get("turn")
        action_id = order.get("action_id")
        key = ("action", action_id) if action_id else ("sequence", sequence) if sequence is not None else ("turn", turn)
        row = {key: order[key] for key in ("turn", "sequence", "action_id", "game_s", "action", "target", "actors",
                                          "resource", "resource_id", "building", "point", "site", "site_advice",
                                          "technology", "work_reassignment", "unit", "queue", "queue_after",
                                          "queue_after_targets", "queue_foundation_id",
                                          "rally_target", "production_kind", "production_order")
               if key in order and order[key] not in (None, [])}
        row.update(action_outcome(order))
        if awaiting := order.get("awaiting_evidence"):
            row["awaiting_evidence"] = awaiting
        if unsent := unsent_actors(order):
            row["remaining_actors"] = unsent
        rows[key] = row
        if turn is not None and not action_id:
            by_turn[turn] = key
    for entry in feedback:
        turn = entry["turn"]
        sequence = entry.get("sequence")
        action_id = entry.get("action_id")
        key = ("action", action_id) if action_id else (
            ("sequence", sequence) if sequence is not None else by_turn.get(turn, ("turn", turn)))
        if key[0] == "sequence":
            older = rows.pop(("turn", turn), {})
            row = rows.setdefault(key, older)
        else:
            row = rows.setdefault(key, {})
        if action_id:
            row["action_id"] = action_id
        else:
            by_turn[turn] = key
        row.update(turn=turn, game_s=entry["game_s"], action=entry["action"], **action_outcome(entry))
        if sequence is not None:
            row["sequence"] = sequence
        target = entry.get("target")
        if target in (None, -1):
            target = entry.get("requested_target")
        if target is not None:
            row["target"] = target
        params = entry.get("applied_parameters") or entry.get("requested_parameters", {})
        row.update({field: params[field] for field in ("actors", "actor", "farms", "resource", "resource_id", "building", "point", "site",
                                                       "direction", "technology", "unit", "queue", "queue_after",
                                                       "queue_after_targets", "queue_foundation_id",
                                                       "rally_target", "production_kind", "production_order", "operation", "item", "count")
                    if field in params and params[field] not in (None, [])})
        if entry["receipt_status"] != "accepted" and "message" in entry:
            row["feedback"] = entry["message"]
        else:
            row.pop("feedback", None)
        details = entry.get("details") or {}
        if last_seen := details.get("last_seen_resource"):
            row["last_seen_resource"] = last_seen
        for key in ("farm_options", "resource_options", "castle_buildings", "farm", "worker", "workers",
                    "already_targeted", "already_queued", "current_target", "conflicting_build",
                    "existing_markets", "market_trade_supported", "passage_gaps", "reduced_access",
                    "footprint_blockers", "town_center_spacing", "redundant_dropoff", "same_area_candidate", "site_alternative",
                    "max_actions", "unsent_actions",
                    "unaffordable", "work_reassignment", "staffing_check", "dependency_outcomes", "ignored_dependencies", "wait_result",
                    "farm_build_results", "farm_assignment_results", "training_orders", "requested_count", "accepted_count", "unsent_count",
                    "resource_kinds", "current_site_targets", "livestock_route",
                    *RESOURCE_RECOVERY_FIELDS):
            if key in details:
                row[key] = details[key]
        if unsent := unsent_actors(entry):
            row["remaining_actors"] = unsent
        if effect := compact_observed_effect(entry.get("observed_effect") or {}):
            row["observed"] = effect
        elif awaiting := entry.get("awaiting_evidence") or entry.get("effect"):
            row["awaiting_evidence"] = awaiting
    for note in reasons:
        key = ("action", note["action_id"]) if note.get("action_id") else by_turn.get(note["turn"], ("turn", note["turn"]))
        row = rows.setdefault(key, {key: note[key] for key in ("turn", "game_s", "action")})
        if note.get("action_id"):
            row["action_id"] = note["action_id"]
        row["reason"] = note["reason"]
    for site in construction:
        key = ("action", site.get("action_id"))
        if key in rows and (effect := compact_observed_effect(dict(site, game_s=game_s))):
            rows[key]["observed"] = effect
    for row in rows.values():
        if row.get("observed"):
            row.pop("awaiting_evidence", None)
    return sorted(rows.values(), key=lambda row: (row["game_s"], row.get("turn", 0)))


def recent_action_summary(commands, feedback, reasons=(), *, limit=6):
    return action_records(commands, feedback, reasons, limit=limit)[-limit:]


def action_facts(request, snapshot):
    action = request["action"]
    if action in ("train", "cancel_villager"):
        return training_observation(snapshot)
    if action == "research_feudal":
        return dict(centers=town_center_targets(snapshot.entities), age=snapshot.age,
                    tech_state=TECH_STATES.get(snapshot.feudal_state, "unknown"),
                    food=snapshot.food, required_food=snapshot.upgrade_food)
    if action == "research_castle":
        return dict(centers=town_center_targets(snapshot.entities), age=snapshot.age,
                    tech_state=TECH_STATES.get(snapshot.castle_state, "unknown"),
                    food=snapshot.food, gold=snapshot.minerals.get("gold"),
                    required_food=snapshot.castle_food_cost, required_gold=snapshot.castle_gold_cost,
                    castle_buildings=castle_building_status(snapshot))
    if action == "research":
        technology = request.get("technology")
        if isinstance(technology, str):
            info = snapshot.economic_techs.get(technology, {})
            return dict(tech_state=research_state(snapshot, technology), cost=info.get("cost"))
        return {}
    if action == "camera":
        return dict(camera=snapshot.camera[:2], zoom=snapshot.zoom)
    facts = {}
    if action == "build":
        building = request.get("building")
        facts.update(wood=snapshot.wood, camera=snapshot.camera[:2])
        if isinstance(building, str) and building in FEUDAL_BUILDINGS:
            facts["required_wood"] = snapshot.building_cost(building)
    target = request.get("resource_id" if action == "build" else "target")
    resource = snapshot.entities.get(entity_reference(target, snapshot.entities))
    if resource is not None:
        quantity = RESOURCE_QUANTITY.get(resource["kind"])
        facts["target_observation"] = dict(id=resource["id"], kind=resource["kind"],
                                           remaining=resource.get(quantity) if quantity else None)
        if action == "continue_build":
            facts["target_observation"].update(build_points=resource.get("build_points"),
                                               required_points=resource.get("required_points"))
    actors = request.get("actors")
    if isinstance(actors, list):
        facts["worker_targets"] = {ident: snapshot.entities[ident]["target"] for ident in actors[:MAX_GATHER_ACTORS]
                                   if type(ident) is int and snapshot.entities.get(ident, {}).get("kind") == "worker"}
    return facts


def resource_recheck(view, report, samples, entry, commands=()):
    """Relate a stale gather ID to a recovery action for its last observed resource area."""
    if entry.get("action") != "gather" or entry.get("reason_code") not in ("invalid_target", "target_unavailable"):
        return None
    reference = entry.get("requested_target")
    suffix = (reference if reference.isdecimal() else reference[1:]) if isinstance(reference, str) else ""
    ident = reference if type(reference) is int else (
        int(suffix) if suffix.isascii() and suffix.isdecimal() and len(suffix) <= 11 else None)
    if ident is None or ident in view.targets:
        return None
    sighting = next((sample for sample in chain((view.snapshot,), reversed(samples))
                     if sample.game_s <= view.snapshot.game_s and sample.view_scope != "compact"
                     and ident in sample.entities), None)
    if sighting is None or entity_reference(reference, sighting.entities) != ident:
        return None
    source = sighting.entities[ident]
    kind = source["kind"]
    stock = STOCK_BY_SOURCE.get(kind)
    quantity = RESOURCE_QUANTITY.get(kind)
    requested_resource = (entry.get("requested_parameters") or {}).get("resource")
    if not quantity or requested_resource not in (None, kind, stock):
        return None
    if source[quantity] <= 0 or view.snapshot.entities.get(ident, {}).get(quantity, source[quantity]) <= 0:
        return None
    point = source["position"][:2]
    sites = report.get(stock, {}).get("sites", ())
    berry_site = referenced_site(sites, f"berries-{ident}") if kind == "berries" else None
    if kind == "berries" and berry_site is None and (entry.get("details") or {}).get("berry_site"):
        return None
    nearby = [row for row in sites if row.get("resource_kind", stock) == kind
              and dist(row["tile"], point) <= WORK_AREA_TILES]
    site = berry_site or min(
        nearby, key=lambda row: (ident not in row.get("source_ids", ()), dist(row["tile"], point)), default=None)
    if site is not None:
        recovery = site_recheck(view, site, commands) if not site.get("current_target_count") or site.get("camera_action") else {}
    else:
        # A single tree or animal may have a known location without a named resource area.
        snapshot = view.snapshot
        checked = any(sighting.game_s < sample.game_s <= snapshot.game_s and sample.view_scope in ("full", "legacy")
                      and dist(sample.camera[:2], point) <= 4 for sample in chain(samples, (snapshot,)))
        if checked:
            recovery = site_recheck(view, dict(tile=point, state="reviewed_no_current_target"), commands)
        else:
            steps = getattr(view, "look_options", {})
            direction = min(steps, key=lambda name: dist(steps[name], point), default=None)
            if direction is None or dist(steps[direction], point) >= dist(snapshot.camera[:2], point):
                return None
            recovery = dict(camera_action=dict(action="camera", direction=direction))
    if recovery:
        return dict(recovery, last_seen_game_s=sighting.game_s,
                    last_seen_resource=dict(kind=kind, remaining=source[quantity], game_s=sighting.game_s),
                    **({"berry_site": berry_site["site"]} if berry_site else {}))
    return None


def observed_action_feedback(view, context, commands, feedback, *, samples=(), linked=()):
    observed = view.snapshot
    accepted = {order["sequence"]: order for order in commands if "sequence" in order}
    births = (training_births([sample for sample in samples if sample.game_s < observed.game_s] + [observed], commands)
              if any(order["action"] == "train_military" for order in accepted.values()) else {})
    recent_sequences = {entry.get("sequence") for entry in feedback}
    recalled = (dict(order, delivery="sent", receipt_status="accepted") for seq, order in accepted.items()
                if seq not in recent_sequences and order.get("action_id") in linked)
    result = []
    for entry in chain(feedback, recalled):
        if context is not None:
            recheck = resource_recheck(view, context.allocation["resource_report"], samples, entry, commands)
            details = entry.get("details") or {}
            if recheck or "berry_site" in details:
                refreshed = {key: value for key, value in details.items() if key not in RESOURCE_RECOVERY_FIELDS}
                entry = dict(entry, details=dict(refreshed, **(recheck or {})))
        if (context is not None and entry["action"] == "gather"
                and entry.get("reason_code") in ("site_without_gather_target", "target_unavailable", "resource_depleted")):
            params = entry.get("applied_parameters") or entry.get("requested_parameters", {})
            if reference := params.get("site"):
                stock, site = find_resource_site(context.allocation["resource_report"], context.work_areas, reference)
                if site is not None:
                    rows = [row for row in site_targets(site, view.targets)
                            if params.get("resource") in (None, stock, row["kind"])]
                    details = {key: value for key, value in (entry.get("details") or {}).items()
                               if key not in (*RESOURCE_RECOVERY_FIELDS, "current_site_targets")}
                    if rows:
                        details["current_site_targets"] = [f"{LABELS[row['kind']]}{row['id']}" for row in rows[:6]]
                    else:
                        details.update(site_recheck(view, site, commands))
                    entry = dict(entry, details=details)
        if context is not None and entry.get("reason_code") == "farm_outside_view":
            farm = entity_reference(entry.get("requested_target"), view.targets)
            staffing = context.allocation.get("staffing", {}).get("farm_jobs", {})
            option = next((row for row in staffing.get("open_farms_to_recheck", ()) if row["site"] == f"P{farm}"), None)
            if option:
                entry = dict(entry, details=dict(entry.get("details") or {}, camera_action=option["camera_action"]))
        order = accepted.get(entry.get("sequence")) if entry["receipt_status"] == "accepted" else None
        if (order is not None and order.get("action_id") and entry.get("action_id")
                and order["action_id"] != entry["action_id"]):
            order = None
        effect = None
        if order is not None and observed.game_s > order["game_s"]:
            effect = observed_effect(view, context, order, birth=births.get(order["sequence"]), samples=samples,
                                     commands=commands)
            review = order.get("work_reassignment")
            if review is None and order["action"] in ("build", "continue_build"):
                review = build_work_reassignment(order, samples)
            if review:
                workforce = getattr(context, "workforce", {})
                food_workers = workforce.get("gathering_by_resource", {}).get("food")
                entry = dict(entry, details=dict(entry.get("details") or {},
                                                work_reassignment=observed_reassignment(
                                                    review, view.farm_states, food_workers=food_workers)))
        result.append(dict(entry, observed_effect=dict(effect, game_s=observed.game_s)) if effect else entry)
    return result


def observed_effect(view, context, order, *, birth=None, samples=(), commands=()):
    action = order["action"]
    observed = view.snapshot
    if action == "gather":
        matching = [ident for ident in order["actors"]
                    if observed.entities.get(ident, {}).get("target") == order["target"]]
        if order.get("queue") and not matching:
            return None
        return dict(state="target_observed" if matching else "target_unconfirmed", workers_matching_target=matching)
    if action == "build":
        return next((site for site in context.placements if site["building"] == order["building"]
                     and site["point"] == order["point"] and site["last_sent_game_s"] == order["game_s"]
                     and all(site[key] == order[key] for key in ("action_id", "sequence")
                             if key in site and key in order)), None)
    if action == "continue_build":
        target = order["target"]
        structure = observed.entities.get(target, {})
        matching = [actor for actor, building in construction_workers(observed).items()
                    if building == target and actor in order["actors"]]
        if structure.get("kind") == order["building"] and complete(structure):
            state = "completed"
        elif matching and unfinished_building(structure):
            state = "construction_target_observed"
        else:
            state = "construction_unconfirmed"
        return dict(state=state, structure_id=target, workers_matching_target=matching)
    if action in ("research_feudal", "research_castle"):
        state = observed.castle_state if action == "research_castle" else observed.feudal_state
        return dict(state=TECH_STATES.get(state, "unknown"), age=observed.age,
                    queue=context.research_queue)
    if action == "research":
        return dict(state=research_state(observed, order["technology"]))
    if action == "camera" and view.last_camera and view.last_camera["sequence"] == order["sequence"]:
        return view.last_camera
    if action == "train":
        return next((center for center in context.production["centers"] if center["id"] == order["target"]
                     and center["last_training_game_s"] == order["game_s"]), None)
    if action in GROUP_MOVES:
        movement = group_movement(order, observed)
        return movement if not order.get("queue") or movement["arrived_ids"] else None
    if action == "stop":
        return worker_stop_result(order, observed)
    if action == "train_military":
        return (dict(state="birth_observed", new_unit=birth[0], **({"new_units": birth} if len(birth) > 1 else {}))
                if birth else dict(state="birth_unconfirmed"))
    if action == "set_rally":
        return rally_evidence(order, observed, samples, commands)
    return None
