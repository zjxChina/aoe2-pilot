"""Shared validation and site feedback for AoE2 map actions."""

from math import dist
from statistics import median

from ..trials.build_evidence import STOCKS
from .building_space import farm_dropoff, finished_dropoffs, site_space
from .build_site import BASE_BUILDINGS, base_layout, footprint_clear, layout_for_point, occupied_tiles
from ..bridge.xs_bridge import SCOUT_MOVE, available_worker
from ..observation.game_observation import RESOURCE_QUANTITY, map_point_visible


REJECTIONS = {
    3: "XS 拒绝了单位或资源命令。依据当前可见对象和闲置状态重新选择。",
    5: "游戏引擎拒绝建筑下令。请重新查看地形、落点、占地和可达性。",
    6: "XS 未通过执行前检查。重新核对空闲村民和画面内坐标。",
    8: "游戏当前木材不足，补足再决定是否建造。",
}


def map_command(decision, observed, current, size):
    if decision["action"] == "scout":
        scout = current.records("scout").get(decision["target"])
        if scout is None:
            raise ValueError("本轮指定的斥候已不可用")
        if not map_point_visible(decision["point"], observed, size):
            raise ValueError("斥候落点超出本帧地图网格，请选当前画面内的一段")
        if dist(scout["position"][:2], decision["point"]) < 1.5:
            raise ValueError("斥候已在该点附近，请选另一个点")
        return SCOUT_MOVE
    if decision["action"] == "camera" and decision.get("site"):
        if any(abs(value - center) > 17 for value, center in zip(decision["point"], current.camera)):
            raise ValueError("该地点离当前镜头太远，请先向它所在方向移一段")
        return 4
    if decision["action"] == "camera" and decision["target"] >= 0:
        target = current.entities.get(decision["target"])
        original = observed.entities.get(decision["target"])
        if target and original and target["kind"] == original["kind"] and target["kind"] in ("scout", "town_center"):
            return 4
        if not target or any(abs(value - center) > 17 for value, center in zip(decision["point"], current.camera)):
            raise ValueError("目标离当前镜头太远，请先向它所在方向移一段")
        return 4
    if (decision["action"] == "build" and decision["building"] == "farm"
            and current.farm_available is False):
        raise ValueError("游戏报告农田尚未解锁。法兰克需先完成磨坊，或考虑其他食物来源。")
    if (decision["action"] == "camera" and decision.get("direction")
            and (current.camera, current.zoom) != (observed.camera, observed.zoom)):
        raise ValueError("视野已变化，请用新画面选择方向")
    if not map_point_visible(decision["point"], observed, size):
        raise ValueError("坐标在可确认地面之外，先用 camera 和目标的资源ID移到中央，再选落点")
    if decision["action"] == "camera":
        return 4
    actor = decision["actors"][0]
    reassign = decision.get("reassign", False)
    if not all(actor in frame.entities and available_worker(frame.entities[actor], reassign)
               for frame in (observed, current)):
        raise ValueError("建造者当前不是空闲村民，或仍在施工。改派已有工作请显式设置 reassign。")
    if decision["resource_id"] is not None:
        anchor = current.entities.get(decision["resource_id"])
        if not anchor or anchor["kind"] != decision["resource"]:
            raise ValueError("该资源已离开当前视野")
        if decision.get("site_grounding") and anchor[RESOURCE_QUANTITY[anchor["kind"]]] <= 0:
            raise ValueError("选址依赖的资源已耗尽，请重新观察该区域")
    grounding = decision.get("site_grounding")
    if grounding:
        if grounding.get("dropoff") and all(row["id"] != grounding["dropoff"]["id"]
                                            for row in finished_dropoffs(current, "food")):
            raise ValueError("农田指定的交粮点已不可用，请重选")
        if not footprint_clear(decision["point"], decision["building"], current, size, occupied_tiles(current)):
            raise ValueError("工具找到的占地已不再可确认，请重新观察该区域")
    cost = current.building_cost(decision["building"])
    if current.wood < cost:
        raise ValueError(f"木材未达到建造预算，需要 {cost:g}，当前 {current.wood}")
    return 6 if reassign else 3


def local_activity(snapshot, point):
    center = min(snapshot.records("town_center").values(), default=None,
                 key=lambda unit: dist(point, unit["position"][:2]))
    workers = snapshot.records("worker").values()
    near = sum(worker["target"] >= 0 and dist(point, worker["position"][:2]) <= 12 for worker in workers)
    return dict(town_center=None if center is None else center["id"],
                town_center_tiles=None if center is None else round(dist(point, center["position"][:2]), 1),
                nearby_working_villagers=near)


def site_context(decision, snapshot, size=None, placements=()):
    point = decision["point"]
    context = dict(site_activity=local_activity(snapshot, point),
                   site_space=site_space(snapshot, point, decision["building"]))
    grounded = decision.get("site_grounding", {})
    if decision["building"] in BASE_BUILDINGS and size is not None:
        context["site_layout"] = grounded.get("layout") or layout_for_point(
            point, decision["building"], base_layout(snapshot, size, occupied_tiles(snapshot, placements)))
    if decision["building"] == "farm":
        dropoffs = [farm_dropoff(point, row) for row in finished_dropoffs(snapshot, "food")]
        context["site_dropoff"] = min(dropoffs, key=lambda row: (row["gap_tiles"], row["straight_tiles"]), default=None)
    if "source_ids" in grounded:
        context["site_resource"] = {key: grounded[key] for key in ("nearest_tiles", "median_tiles", "existing_median_tiles")}
        context["site_resource"]["count"] = len(grounded["source_ids"])
    if decision["resource_id"] is None:
        return context
    anchor = snapshot.entities[decision["resource_id"]]
    kind = anchor["kind"]
    group = [unit for unit in snapshot.records(kind).values() if unit[RESOURCE_QUANTITY[kind]] > 0
             and dist(unit["position"][:2], anchor["position"][:2]) <= 6]
    context.update(resource_position=list(anchor["position"][:2]),
                   visible_group=grounded.get("source_ids", sorted(unit["id"] for unit in group)))
    if group and "source_ids" not in grounded:
        dropoffs = [unit["position"][:2] for unit in finished_dropoffs(snapshot, STOCKS[kind])]
        proposed = [dist(point, unit["position"][:2]) for unit in group]
        existing = [min(dist(site, unit["position"][:2]) for site in dropoffs) for unit in group] if dropoffs else []
        context["site_resource"] = dict(count=len(group), nearest_tiles=round(min(proposed), 1),
                                        median_tiles=round(median(proposed), 1),
                                        existing_median_tiles=round(median(existing), 1) if existing else None)
    return context


def build_site_review(decision):
    """Flag placement tradeoffs once so the model can choose whether to keep its proposal."""
    group = decision.get("site_resource")
    activity = decision["site_activity"]
    space = decision["site_space"]
    farm_delivery = decision.get("site_dropoff")
    checks = []
    if space["resources"] or any(row["overlaps"] for row in space["neighbors"]):
        checks.append("possible_footprint_overlap")
    if decision["building"] in BASE_BUILDINGS and space["tight_food_edge"]:
        checks.append("tight_food_area_edge")
    layout = decision.get("site_layout")
    if layout and layout["food_work_tiles"]:
        checks.append("near_active_food_work")
    if layout and layout["farm_space_tiles"]:
        checks.append("uses_farm_space")
    if farm_delivery and farm_delivery["gap_tiles"] >= 2:
        checks.append("farm_far_from_dropoff")
    if (decision["building"] == "mill" and not group
            and any(row["kind"] == "town_center" and row["gap_tiles"] < 1 for row in space["neighbors"])):
        checks.append("mill_tight_to_town_center")
    if decision["building"] == "lumber_camp" and len(decision.get("visible_group", ())) < 5:
        checks.append("small_tree_group")
    if group and group["nearest_tiles"] > 4.5:
        checks.append("far_from_resource_group")
    if group and group["existing_median_tiles"] is not None and group["median_tiles"] >= group["existing_median_tiles"]:
        checks.append("does_not_shorten_dropoff")
    if (decision["resource_id"] is None and activity["town_center_tiles"] is not None
            and activity["town_center_tiles"] > 20 and activity["nearby_working_villagers"] < 2):
        checks.append("far_from_current_economy")
    if not checks:
        return None
    return dict(building=decision["building"], point=decision["point"], resource_id=decision["resource_id"],
                checks=checks, site_activity=activity, site_resource=group, site_space=space,
                site_dropoff=farm_delivery, site_grounding=decision.get("site_grounding"), site_layout=layout)
