"""Validate native production rally settings without touching existing units."""

from ..bridge.xs_bridge import MAP_RESOURCES, PRODUCTION_BUILDINGS, STOCK_BY_SOURCE, command_verb
from ..observation.game_observation import RESOURCE_QUANTITY, map_point_visible
from ..trials.build_evidence import complete
from .action_feedback import ActionCheckError
from .action_protocol import entity_reference, map_point


def production_building(row):
    return row.get("kind") in PRODUCTION_BUILDINGS and (row["kind"] == "town_center" or complete(row))


def parse_rally(request, view):
    snapshot = view.snapshot
    building = entity_reference(request.get("building"), snapshot.entities)
    row = snapshot.entities.get(building, {})
    if not production_building(row) or building not in snapshot.rally_points:
        message = "请选择 production_rallies 中已完工的己方生产建筑。"
        if not snapshot.rally_points:
            message = "当前监听未提供可设集结点的生产建筑。可核对本地 XS 模组版本。"
        raise ActionCheckError("rally_building_unavailable", message)
    target, point = request.get("target"), request.get("point")
    if (target is None) == (point is None):
        raise ActionCheckError("invalid_rally_destination", "集结目标请用 point 或 target，两项选一。")
    decision = dict(action="set_rally", target=building, production_kind=row["kind"], actors=[])
    if target is None:
        return dict(decision, point=map_point(request))
    ident = entity_reference(target, view.targets)
    destination = view.targets.get(ident, {})
    kind = destination.get("kind")
    if row["kind"] != "town_center" or kind not in MAP_RESOURCES:
        raise ActionCheckError("invalid_rally_resource", "城镇中心可选本轮可采资源。军事建筑请用 point。")
    return dict(decision, rally_target=ident, resource=kind, rally_resource=STOCK_BY_SOURCE[kind])


def validate_rally(decision, observed, current, size):
    building = current.entities.get(decision["target"], {})
    if not production_building(building) or building["kind"] != decision["production_kind"]:
        raise ActionCheckError("rally_building_unavailable", "最新观察中该己方生产建筑已不可用。")
    if "rally_target" in decision:
        resource = decision["resource"]
        row = current.entities.get(decision["rally_target"], {})
        if row.get("kind") != resource or row.get(RESOURCE_QUANTITY[resource], 0) <= 0:
            raise ActionCheckError("rally_resource_unavailable", "该资源在最新观察中已不可派工。")
        point = row["position"][:2]
    else:
        point = decision["point"]
    if not map_point_visible(point, observed, size):
        raise ActionCheckError("point_outside_view", "集结点请用当前画面内的地面或可采资源。")
    return command_verb("set_rally")
