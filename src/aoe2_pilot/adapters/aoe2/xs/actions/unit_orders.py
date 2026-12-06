"""Validate orders for units beyond the economic worker path."""

from math import dist

from ..bridge.xs_bridge import LABELS, MAX_MOVE_ACTORS, MILITARY_BUILDINGS, MILITARY_UNITS, STOP_ACTION, STOP_ORDER, command_verb
from ..observation.game_observation import map_point_visible
from ..trials.build_evidence import complete
from .action_feedback import ActionCheckError
from .action_protocol import entity_reference, map_point, parse_decision
from .building_space import access_layout, edge_tiles, finished_dropoffs, footprint_bounds, placed_footprints
from .worker_queue import bind_worker_queue


GROUP_MOVES = {"bring_livestock": "owned_livestock", "rally_army": "military", "worker_move": "worker"}
UNIT_ACTIONS = {*GROUP_MOVES, "train_military", "stop"}
ARRIVAL_RADIUS = 2.5
LIVESTOCK_MOTION_WINDOW_GAME_S = 5
LIVESTOCK_MOTION_TILES = 0.1


def military_building(snapshot, ident, kind):
    building = snapshot.entities.get(ident, {})
    return building.get("kind") == kind and complete(building)


def military_observation(snapshot):
    options = {}
    for unit, row in snapshot.military_options.items():
        _, kind = MILITARY_UNITS[unit]
        options[unit] = dict(row, building=kind, targets=[f"{LABELS[kind]}{ident}"
                            for ident in snapshot.records(kind) if military_building(snapshot, ident, kind)])
    return dict(buildable={kind: snapshot.buildable_castle_buildings.get(kind) for kind in sorted(MILITARY_BUILDINGS)},
                training=options, units=[dict(id=ident, unit=row["unit"], tile=row["position"][:2])
                                         for ident, row in snapshot.military.items()])


def livestock_dropoff(snapshot, reference):
    destinations = {row["id"]: row for row in finished_dropoffs(snapshot, "food")}
    dropoff = destinations.get(entity_reference(reference, destinations))
    if dropoff is None:
        raise ActionCheckError("livestock_dropoff_unavailable", "请选择仍存在且已完工的己方城镇中心或磨坊。")
    return dropoff


def livestock_return_point(dropoff, actors, observed, current, placements):
    """Choose an unoccupied approach tile using the last view and current building footprints."""
    layout = current if current.view_scope in ("full", "legacy") else observed
    occupied, _, _, _ = access_layout(layout, placed_footprints(current, placements))
    bounds = footprint_bounds(dropoff["position"], dropoff["kind"])
    open_edges = edge_tiles(bounds) - occupied
    if not open_edges:
        raise ActionCheckError("no_livestock_return_point", "所选交粮点周围没有观测到可用的落脚格。")
    herd = [current.owned_livestock[actor]["position"][:2] for actor in actors]
    points = [(x + 0.5, y + 0.5) for x, y in open_edges]
    return list(min(points, key=lambda point: (sum(dist(point, tile) for tile in herd), point)))


def active_livestock_routes(snapshot, samples, commands):
    """Track recently issued or still moving orders from accepted commands and positions."""
    orders = {actor: order for order in commands
              if order["action"] == "bring_livestock" and order["game_s"] <= snapshot.game_s
              for actor in order["actors"] if actor in snapshot.owned_livestock}
    positions = {actor: snapshot.owned_livestock[actor]["position"][:2] for actor in orders}
    orders = {actor: order for actor, order in orders.items() if dist(positions[actor], order["point"]) > ARRIVAL_RADIUS}
    if not orders:
        return {}
    first_move = min(order["game_s"] for order in orders.values())
    moving = set()
    for sample in reversed(samples):
        if sample.game_s >= snapshot.game_s:
            continue
        if sample.game_s < first_move:
            break
        for actor, order in tuple(orders.items()):
            if sample.game_s < order["game_s"]:
                continue
            unit = sample.owned_livestock.get(actor)
            if unit is None or dist(unit["position"][:2], order["point"]) <= ARRIVAL_RADIUS:
                del orders[actor]
            elif (snapshot.game_s - sample.game_s <= LIVESTOCK_MOTION_WINDOW_GAME_S
                  and dist(unit["position"][:2], positions[actor]) >= LIVESTOCK_MOTION_TILES):
                moving.add(actor)
        if not orders:
            break
    return {actor: (order, "in_transit" if actor in moving else "movement_unconfirmed")
            for actor, order in orders.items()
            if actor in moving or snapshot.game_s - order["game_s"] <= LIVESTOCK_MOTION_WINDOW_GAME_S}


def check_livestock_route(decision, dropoff, snapshot, samples, commands):
    routes = active_livestock_routes(snapshot, samples, commands)
    actors, target = decision["actors"], dropoff["id"]
    if all(actor in routes and routes[actor][0]["target"] == target for actor in actors):
        moving = [actor for actor in actors if routes[actor][1] == "in_transit"]
        tag = f"{LABELS[dropoff['kind']]}{target}"
        status = ("正在赶路" if len(moving) == len(actors)
                  else "已下令，部分或全部位置仍待更新")
        raise ActionCheckError("livestock_already_en_route", f"这批羊前往 {tag}，{status}，本次未重复发送。",
                               details=dict(livestock_route=dict(actors=actors, target=tag, in_transit_ids=moving)))


def moving_units(snapshot, action):
    group = GROUP_MOVES[action]
    return snapshot.records("worker") if group == "worker" else getattr(snapshot, group)


def parse_unit_order(request, snapshot):
    action = request["action"]
    if action in ("move", "stop") or action in GROUP_MOVES:
        actors = request.get("actors")
        if (not isinstance(actors, list) or not 1 <= len(actors) <= MAX_MOVE_ACTORS
                or any(type(actor) is not int for actor in actors)
                or len(set(actors)) != len(actors)):
            raise ActionCheckError("invalid_group", "请选择本轮列出的 1 到 4 个不同的己方单位编号。")
        if action == "move" and all(snapshot.entities.get(actor, {}).get("kind") == "worker" for actor in actors):
            action = "worker_move"
        if action in ("worker_move", "stop"):
            if any(snapshot.entities.get(actor, {}).get("kind") != "worker" for actor in actors):
                raise ActionCheckError("invalid_worker_group", "请选择仍可用的己方村民编号。")
            if request.get("target") is not None:
                raise ActionCheckError("invalid_move_destination", "村民移动使用 point，停止只需要 actors。")
            queued = request.get("queue") is True
            if queued and (action == "stop" or len(actors) != 1 or request.get("reassign") is True):
                raise ActionCheckError("invalid_worker_queue", "仅可给一名村民追加移动，请省略 reassign。")
            order = dict(action=action, actors=actors, target=-1)
            if action == "stop":
                if request.get("point") is not None:
                    raise ActionCheckError("invalid_stop_destination", "停止只需要 actors。")
                return order
            order["point"] = map_point(request)
            if queued:
                order["queue"] = True
            elif request.get("reassign") is True:
                order["reassign"] = True
            return order
        if request.get("queue") is True:
            raise ActionCheckError("invalid_worker_queue", "目前追加移动用于一名村民。")
        if action == "move":
            if len(actors) == 1 and snapshot.entities.get(actors[0], {}).get("kind") == "scout":
                if request.get("target") is not None:
                    raise ActionCheckError("invalid_move_destination", "移动斥候时请用 point 指定地面。")
                return parse_decision(dict(action="scout", target=actors[0], point=request.get("point")),
                                      snapshot.entities, map_actions=True, feudal=True)
            action = next((name for name in ("bring_livestock", "rally_army")
                           if all(actor in moving_units(snapshot, name) for actor in actors)), None)
            if action is None:
                raise ActionCheckError("invalid_group", "请选择同一类当前可移动的己方单位。")
            if action == "rally_army" and request.get("target") is not None:
                raise ActionCheckError("invalid_move_destination", "移动部队时请用 point 指定集结地面。")
        elif any(actor not in moving_units(snapshot, action) for actor in actors):
            raise ActionCheckError("invalid_group", "请选择本轮列出的 1 到 4 个不同的己方单位编号。")
        if action == "bring_livestock":
            reference = request.get("target")
            if reference not in (None, -1):
                if request.get("point") is not None:
                    raise ActionCheckError("ambiguous_livestock_destination", "赶牲畜时请指定交粮点或地面点位，两项选一。")
                dropoff = livestock_dropoff(snapshot, reference)
                return dict(action=action, actors=actors, target=dropoff["id"])
            if request.get("point") is None:
                raise ActionCheckError("missing_livestock_destination", "用 target 指定 livestock_dropoffs 里的交粮点。")
        return dict(action=action, actors=actors, target=-1, point=map_point(request))
    unit = request.get("unit")
    if not isinstance(unit, str) or unit not in MILITARY_UNITS:
        raise ActionCheckError("unsupported_military_unit", "请从 military.training 选择兵种。")
    return dict(action=action, target=entity_reference(request.get("target"), snapshot.entities), actors=[], unit=unit)


def validate_unit_order(decision, observed, current, size, *, placements=(), queue_predecessor=None,
                        samples=(), commands=()):
    action = decision["action"]
    if action == "stop":
        if any(current.entities.get(actor, {}).get("kind") != "worker" for actor in decision["actors"]):
            raise ActionCheckError("worker_unavailable", "至少一名村民在最新观察中已不可用。")
        return command_verb(action)
    if action in GROUP_MOVES:
        units = moving_units(current, action)
        if any(actor not in units for actor in decision["actors"]):
            raise ActionCheckError("group_units_unavailable", "至少一个单位已不再可用，请根据新观察重新选择。")
        if action == "bring_livestock" and decision["target"] != -1:
            dropoff = livestock_dropoff(current, decision["target"])
            check_livestock_route(decision, dropoff, current, samples, commands)
            decision["point"] = livestock_return_point(dropoff, decision["actors"], observed, current, placements)
        elif not map_point_visible(decision["point"], observed, size):
            raise ActionCheckError("point_outside_view", "请选择当前画面中可确认的空地。")
        if action == "worker_move":
            if decision.get("queue"):
                bind_worker_queue(decision, current, queue_predecessor)
            elif not decision.get("reassign"):
                from .map_action_checks import require_available_worker

                for actor in decision["actors"]:
                    require_available_worker(actor, observed, current, False)
        decision["start_positions"] = {actor: list(units[actor]["position"][:2]) for actor in decision["actors"]}
        return command_verb(action, reassign=decision.get("reassign", False), queue=decision.get("queue", False))
    unit = decision["unit"]
    _, kind = MILITARY_UNITS[unit]
    if not military_building(current, decision["target"], kind):
        raise ActionCheckError("invalid_military_building", "请选择该兵种可用的已完工己方建筑。")
    option = current.military_options.get(unit)
    if not option or not option["available"]:
        raise ActionCheckError("military_unit_unavailable", "游戏当前未开放该兵种。")
    if current.population >= current.cap:
        raise ActionCheckError("population_full", "当前人口已满。")
    cost = {resource: amount for resource, amount in option["cost"].items() if amount > 0}
    stocks = dict(food=current.food, wood=current.wood, **current.minerals)
    if any(stocks.get(resource, -1) < amount for resource, amount in cost.items()):
        raise ActionCheckError("military_training_unaffordable", "当前库存无法覆盖该兵种的实际费用。",
                               details={"cost": cost, "stocks": stocks})
    decision["training_cost"] = cost
    return command_verb("train_military")


def group_movement(decision, snapshot):
    units = moving_units(snapshot, decision["action"])
    start_positions = decision.get("start_positions", {})
    arrived, moved, missing = [], [], []
    for actor in decision["actors"]:
        if actor not in units:
            missing.append(actor)
            continue
        tile = units[actor]["position"][:2]
        if dist(tile, decision["point"]) <= ARRIVAL_RADIUS:
            arrived.append(actor)
        start = start_positions.get(actor, start_positions.get(str(actor)))
        if not decision.get("queue") and start and dist(tile, start) >= 0.5:
            moved.append(actor)
    return dict(state="arrived" if len(arrived) == len(decision["actors"]) else "arrival_unconfirmed",
                arrived_ids=arrived, moved_ids=moved, unavailable_ids=missing)


def worker_stop_result(decision, snapshot):
    units = snapshot.records("worker")
    stopped = [actor for actor in decision["actors"] if actor in units and units[actor]["target"] == -1
               and units[actor]["action"] in (-1, STOP_ACTION) and units[actor].get("order", -1) in (-1, STOP_ORDER)]
    return dict(state="stopped" if len(stopped) == len(decision["actors"]) else "stop_unconfirmed", stopped_ids=stopped,
                unavailable_ids=[actor for actor in decision["actors"] if actor not in units])
