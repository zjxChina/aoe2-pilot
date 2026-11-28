"""Facts at the action boundary and later observations linked to its receipt."""

from ..actions.action_protocol import entity_reference
from ..bridge.xs_bridge import FEUDAL_BUILDINGS, MAX_GATHER_ACTORS
from ..trials.feudal_goal import TECH_STATES
from .game_observation import RESOURCE_QUANTITY
from .production import town_center_targets, training_observation


def recent_action_summary(commands, feedback, reasons=(), *, limit=6):
    """Join recent commands, receipts and reasons without treating a send as success."""
    rows = {}
    by_turn = {}
    for order in commands[-limit:]:
        sequence, turn = order["sequence"], order.get("turn")
        row = {key: order[key] for key in ("turn", "sequence", "game_s", "action", "target", "actors",
                                          "resource", "resource_id", "building", "point", "site", "site_advice")
               if key in order and order[key] not in (None, [])}
        rows["sequence", sequence] = dict(row, delivery="sent", receipt_status="accepted")
        if turn is not None:
            by_turn[turn] = ("sequence", sequence)
    for entry in feedback:
        turn = entry["turn"]
        sequence = entry.get("sequence")
        key = ("sequence", sequence) if sequence is not None else by_turn.get(turn, ("turn", turn))
        if key[0] == "sequence":
            older = rows.pop(("turn", turn), {})
            row = rows.setdefault(key, older)
        else:
            row = rows.setdefault(key, {})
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
        row.update({field: params[field] for field in ("actors", "resource", "resource_id", "building", "point", "site",
                                                        "direction") if field in params and params[field] not in (None, [])})
        if entry["receipt_status"] != "accepted":
            row.update(reason_code=entry["reason_code"], feedback=entry["message"])
        else:
            row.pop("reason_code", None)
            row.pop("feedback", None)
        if recovery := (entry.get("details") or {}).get("camera_action"):
            row["camera_action"] = recovery
        if entry.get("dispatch", {}).get("remaining_actors"):
            row["remaining_actors"] = entry["dispatch"]["remaining_actors"]
        if effect := entry.get("observed_effect"):
            row["observed"] = {key: effect[key] for key in (
                "state", "game_s", "workers_matching_target", "structure_id", "delivery",
                "site_destination", "accepted_pending_birth_at_least", "player_births_since_last_training_receipt")
                if key in effect}
        elif entry.get("effect"):
            row["observed"] = {"state": entry["effect"]}
    for note in reasons:
        key = by_turn.get(note["turn"], ("turn", note["turn"]))
        row = rows.setdefault(key, {key: note[key] for key in ("turn", "game_s", "action")})
        row["reason"] = note["reason"]
    return sorted(rows.values(), key=lambda row: (row["game_s"], row.get("turn", 0)))[-limit:]


def action_facts(request, snapshot):
    action = request["action"]
    if action == "train":
        return training_observation(snapshot)
    if action == "research_feudal":
        return dict(centers=town_center_targets(snapshot.entities), age=snapshot.age,
                    tech_state=TECH_STATES.get(snapshot.feudal_state, "unknown"),
                    food=snapshot.food, required_food=snapshot.upgrade_food)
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


def observed_action_feedback(view, context, commands, feedback):
    observed = view.snapshot
    accepted = {order["sequence"]: order for order in commands if "sequence" in order}
    result = []
    for entry in feedback:
        order = accepted.get(entry.get("sequence")) if entry["receipt_status"] == "accepted" else None
        effect = None
        if order is not None and observed.game_s > order["game_s"]:
            effect = observed_effect(view, context, order)
        result.append(dict(entry, observed_effect=dict(effect, game_s=observed.game_s)) if effect else entry)
    return result


def observed_effect(view, context, order):
    action = order["action"]
    observed = view.snapshot
    if action == "gather":
        matching = [ident for ident in order["actors"]
                    if observed.entities.get(ident, {}).get("target") == order["target"]]
        return dict(state="target_observed" if matching else "target_unconfirmed", workers_matching_target=matching)
    if action == "build":
        return next((site for site in context.placements if site["building"] == order["building"]
                     and site["point"] == order["point"] and site["last_sent_game_s"] == order["game_s"]), None)
    if action == "research_feudal":
        return dict(state=TECH_STATES.get(observed.feudal_state, "unknown"), age=observed.age,
                    queue=context.research_queue)
    if action == "camera" and view.last_camera and view.last_camera["sequence"] == order["sequence"]:
        return view.last_camera
    if action == "train":
        return next((center for center in context.production["centers"] if center["id"] == order["target"]
                     and center["last_training_game_s"] == order["game_s"]), None)
    return None
