"""Facts at the action boundary and later observations linked to its receipt."""

from itertools import chain
from math import dist

from ..actions.action_protocol import entity_reference
from ..actions.economic_research import research_state
from ..actions.unit_orders import GROUP_MOVES, group_movement
from ..bridge.xs_bridge import FEUDAL_BUILDINGS, MAX_GATHER_ACTORS, TECH_STATES
from ..trials.castle_goal import castle_building_status
from ..trials.army_goal import training_births
from .game_observation import RESOURCE_QUANTITY
from .production import town_center_targets, training_observation
from .work_area import WORK_AREA_TILES
from .work_continuity import observed_reassignment


def recent_action_summary(commands, feedback, reasons=(), *, limit=6):
    """Join recent commands, receipts and reasons without treating a send as success."""
    rows = {}
    by_turn = {}
    for order in commands[-limit:]:
        sequence, turn = order.get("sequence"), order.get("turn")
        action_id = order.get("action_id")
        key = ("action", action_id) if action_id else ("sequence", sequence) if sequence is not None else ("turn", turn)
        row = {key: order[key] for key in ("turn", "sequence", "action_id", "game_s", "action", "target", "actors",
                                          "resource", "resource_id", "building", "point", "site", "site_advice",
                                          "technology", "work_reassignment", "unit")
               if key in order and order[key] not in (None, [])}
        rows[key] = dict(row, delivery="sent", receipt_status="accepted")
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
        row.update(turn=turn, game_s=entry["game_s"], action=entry["action"],
                   delivery=entry["delivery"], receipt_status=entry["receipt_status"])
        if sequence is not None:
            row["sequence"] = sequence
        target = entry.get("target")
        if target in (None, -1):
            target = entry.get("requested_target")
        if target is not None:
            row["target"] = target
        params = entry.get("applied_parameters") or entry.get("requested_parameters", {})
        row.update({field: params[field] for field in ("actors", "actor", "resource", "resource_id", "building", "point", "site",
                                                        "direction", "technology", "unit") if field in params and params[field] not in (None, [])})
        if entry["receipt_status"] != "accepted":
            row.update(reason_code=entry["reason_code"], feedback=entry["message"])
        else:
            row.pop("reason_code", None)
            row.pop("feedback", None)
        details = entry.get("details") or {}
        if recovery := details.get("camera_action"):
            row["camera_action"] = recovery
        for key in ("farm_options", "resource_options", "castle_buildings", "farm", "worker", "conflicting_build",
                    "existing_markets", "market_trade_supported", "passage_gaps", "reduced_access",
                    "footprint_blockers", "same_area_candidate", "site_alternative", "max_actions", "unsent_actions",
                    "unaffordable", "work_reassignment", "dependency_outcomes"):
            if key in details:
                row[key] = details[key]
        if entry.get("dispatch", {}).get("remaining_actors"):
            row["remaining_actors"] = entry["dispatch"]["remaining_actors"]
        if effect := entry.get("observed_effect"):
            row["observed"] = {key: effect[key] for key in (
                "state", "game_s", "workers_matching_target", "structure_id", "delivery",
                "site_destination", "accepted_pending_birth_at_least", "player_births_since_last_training_receipt",
                "arrived_ids", "moved_ids", "unavailable_ids", "new_unit")
                if key in effect}
        elif entry.get("effect"):
            row["observed"] = {"state": entry["effect"]}
    for note in reasons:
        key = ("action", note["action_id"]) if note.get("action_id") else by_turn.get(note["turn"], ("turn", note["turn"]))
        row = rows.setdefault(key, {key: note[key] for key in ("turn", "game_s", "action")})
        if note.get("action_id"):
            row["action_id"] = note["action_id"]
        row["reason"] = note["reason"]
    return sorted(rows.values(), key=lambda row: (row["game_s"], row.get("turn", 0)))[-limit:]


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
    actors = request.get("actors")
    if isinstance(actors, list):
        facts["worker_targets"] = {ident: snapshot.entities[ident]["target"] for ident in actors[:MAX_GATHER_ACTORS]
                                   if type(ident) is int and snapshot.entities.get(ident, {}).get("kind") == "worker"}
    return facts


def mining_recheck(view, report, samples, entry):
    """Relate an unavailable mine ID to a currently actionable camera site."""
    if entry.get("action") != "gather" or entry.get("reason_code") != "invalid_target":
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
    mine = sighting.entities[ident]
    kind = mine["kind"]
    requested_resource = entry.get("requested_parameters", {}).get("resource")
    if kind not in ("gold", "stone") or requested_resource not in (None, kind):
        return None
    if mine[RESOURCE_QUANTITY[kind]] <= 0:
        return None
    candidates = (row for row in report[kind]["sites"] if row.get("camera_action"))
    site = min(candidates, key=lambda row: dist(row["tile"], mine["position"][:2]), default=None)
    if site is None or dist(site["tile"], mine["position"][:2]) > WORK_AREA_TILES:
        return None
    return dict(camera_action=site["camera_action"], last_seen_game_s=sighting.game_s)


def observed_action_feedback(view, context, commands, feedback, *, samples=()):
    observed = view.snapshot
    accepted = {order["sequence"]: order for order in commands if "sequence" in order}
    births = (training_births([sample for sample in samples if sample.game_s < observed.game_s] + [observed], commands)
              if any(order["action"] == "train_military" for order in accepted.values()) else {})
    result = []
    for entry in feedback:
        if context is not None and (recheck := mining_recheck(view, context.allocation["resource_report"], samples, entry)):
            entry = dict(entry, details=dict(entry.get("details") or {}, **recheck))
        order = accepted.get(entry.get("sequence")) if entry["receipt_status"] == "accepted" else None
        effect = None
        if order is not None and observed.game_s > order["game_s"]:
            effect = observed_effect(view, context, order, birth=births.get(order["sequence"]))
            if review := order.get("work_reassignment"):
                entry = dict(entry, details=dict(entry.get("details") or {},
                                                work_reassignment=observed_reassignment(review, view.farm_states)))
        result.append(dict(entry, observed_effect=dict(effect, game_s=observed.game_s)) if effect else entry)
    return result


def observed_effect(view, context, order, *, birth=None):
    action = order["action"]
    observed = view.snapshot
    if action == "gather":
        matching = [ident for ident in order["actors"]
                    if observed.entities.get(ident, {}).get("target") == order["target"]]
        return dict(state="target_observed" if matching else "target_unconfirmed", workers_matching_target=matching)
    if action == "build":
        return next((site for site in context.placements if site["building"] == order["building"]
                     and site["point"] == order["point"] and site["last_sent_game_s"] == order["game_s"]), None)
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
        return group_movement(order, observed)
    if action == "train_military":
        return dict(state="birth_observed", new_unit=birth) if birth else dict(state="birth_unconfirmed")
    return None
