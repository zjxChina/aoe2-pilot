"""Validate orders for units beyond the economic worker path."""

from math import dist

from ..bridge.xs_bridge import LABELS, MAX_MOVE_ACTORS, MILITARY_BUILDINGS, MILITARY_UNITS, command_verb
from ..observation.game_observation import map_point_visible
from ..trials.build_evidence import complete
from .action_feedback import ActionCheckError
from .action_protocol import entity_reference, map_point


GROUP_MOVES = {"bring_livestock": ("owned_livestock", command_verb("bring_livestock")),
               "rally_army": ("military", command_verb("rally_army"))}
UNIT_ACTIONS = {*GROUP_MOVES, "train_military"}
ARRIVAL_RADIUS = 2.5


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


def parse_unit_order(request, snapshot):
    action = request["action"]
    if action in GROUP_MOVES:
        units = getattr(snapshot, GROUP_MOVES[action][0])
        actors = request.get("actors")
        if (not isinstance(actors, list) or not 1 <= len(actors) <= MAX_MOVE_ACTORS
                or any(type(actor) is not int or actor not in units for actor in actors)
                or len(set(actors)) != len(actors)):
            raise ActionCheckError("invalid_group", "请选择本轮列出的 1 到 4 个不同的己方单位编号。")
        return dict(action=action, actors=actors, target=-1, point=map_point(request))
    unit = request.get("unit")
    if not isinstance(unit, str) or unit not in MILITARY_UNITS:
        raise ActionCheckError("unsupported_military_unit", "请从 military.training 选择兵种。")
    return dict(action=action, target=entity_reference(request.get("target"), snapshot.entities), actors=[], unit=unit)


def validate_unit_order(decision, observed, current, size):
    action = decision["action"]
    if action in GROUP_MOVES:
        attribute, verb = GROUP_MOVES[action]
        units = getattr(current, attribute)
        if any(actor not in units for actor in decision["actors"]):
            raise ActionCheckError("group_units_unavailable", "至少一个单位已不再可用，请根据新观察选人。")
        if not map_point_visible(decision["point"], observed, size):
            raise ActionCheckError("point_outside_view", "请选择当前画面中可确认的空地。")
        decision["start_positions"] = {actor: list(units[actor]["position"][:2]) for actor in decision["actors"]}
        return verb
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
    units = getattr(snapshot, GROUP_MOVES[decision["action"]][0])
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
        if start and dist(tile, start) >= 0.5:
            moved.append(actor)
    return dict(state="arrived" if len(arrived) == len(decision["actors"]) else "arrival_unconfirmed",
                arrived_ids=arrived, moved_ids=moved, unavailable_ids=missing)
