"""Shared validation and site feedback for AoE2 map actions."""

from math import dist
from statistics import median

from ..trials.build_evidence import STOCKS, complete, deposit
from .building_space import existing_delivery, farm_dropoff, finished_dropoffs, site_space
from .build_site import BASE_BUILDINGS, EXTRA_OCCUPANCY_BUILDINGS, base_layout, farm_view_error, footprint_clear
from .build_site import layout_for_point, occupied_tiles, overlaps_resource_tiles, recent_resource_obstacles
from .action_feedback import ActionCheckError
from ..bridge.xs_bridge import RESOURCES, SCOUT_MOVE, available_worker
from ..observation.game_observation import RESOURCE_QUANTITY, map_point_visible
from ..observation.work_area import DELIVERY_HISTORY_GAME_S, MIN_FOREST_TREES, WORK_AREA_TILES


REJECTIONS = {
    3: "XS 拒绝了单位或资源命令。依据当前可见对象和闲置状态重新选择。",
    5: "游戏引擎拒绝建筑下令。请重新查看地形、落点、占地和可达性。",
    6: "XS 未通过执行前检查。重新核对空闲村民和画面内坐标。",
    8: "游戏当前木材不足，补足再决定是否建造。",
    14: "XS 未确认目标是镜头范围内已完工的己方农田，或农田派工人数超过一名。",
    15: "XS 未确认农田派工的村民属于己方且当前可调动。",
}

LOCAL_VILLAGER_TRAVEL_TILES = 34


def check_villager_travel(decision, snapshot, point):
    if decision.get("allow_long_travel") is True:
        return
    travel = {worker: round(dist(snapshot.entities[worker]["position"][:2], point[:2]), 1)
              for worker in decision["actors"]}
    distant = {worker: tiles for worker, tiles in travel.items() if tiles > LOCAL_VILLAGER_TRAVEL_TILES}
    if distant:
        body = "、".join(f"{worker} 距目标 {tiles:g} 格" for worker, tiles in distant.items())
        raise ActionCheckError("long_villager_travel",
                               f"{body}（直线估计）。请核对村民实际位置并考虑附近目标。"
                               "若确实要远距离转场，说明用途并附 allow_long_travel:true。",
                               details={"worker_travel_tiles": distant})


def map_command(decision, observed, current, size, *, samples=()):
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
            raise ActionCheckError("site_out_of_reach", "该地点离当前镜头太远，请先向它所在方向移一段")
        return 4
    if decision["action"] == "camera" and decision["target"] >= 0:
        target = current.entities.get(decision["target"])
        original = observed.entities.get(decision["target"])
        if original and original["kind"] == "scout":
            raise ActionCheckError("scout_camera_disabled", "斥候独立探路。请使用固定地点切镜头。")
        if target and original and target["kind"] == original["kind"] == "town_center":
            return 4
        if not target or any(abs(value - center) > 17 for value, center in zip(decision["point"], current.camera)):
            raise ValueError("目标离当前镜头太远，请先向它所在方向移一段")
        return 4
    if (decision["action"] == "build" and decision["building"] == "farm"
            and current.farm_available is False):
        raise ValueError("游戏报告本局当前无法建造农田。")
    if (decision["action"] == "camera" and decision.get("direction")
            and (current.camera, current.zoom) != (observed.camera, observed.zoom)):
            raise ActionCheckError("view_changed", "视野已变化，请用新画面选择方向")
    if not map_point_visible(decision["point"], observed, size):
        if decision["action"] == "build" and decision["building"] == "farm":
            raise farm_view_error(observed, decision["point"])
        raise ActionCheckError("point_outside_view", "坐标在可确认地面之外，先用 camera 和目标的资源ID移到中央，再选落点")
    if decision["action"] == "camera":
        return 4
    actor = decision["actors"][0]
    reassign = decision.get("reassign", False)
    if not all(actor in frame.entities and available_worker(frame.entities[actor], reassign)
               for frame in (observed, current)):
        raise ActionCheckError("worker_unavailable", "建造者当前不是空闲村民，或仍在施工。改派已有工作请显式设置 reassign。")
    check_villager_travel(decision, current, decision["point"])
    if decision["resource_id"] is not None:
        anchor = current.entities.get(decision["resource_id"])
        if not anchor or anchor["kind"] != decision["resource"]:
            raise ActionCheckError("target_unavailable", "该资源已离开当前视野")
        if anchor[RESOURCE_QUANTITY[anchor["kind"]]] <= 0:
            raise ActionCheckError("resource_depleted", "选址依赖的资源已耗尽，请重新观察该区域")
    grounding = decision.get("site_grounding")
    building = decision["building"]
    if building in EXTRA_OCCUPANCY_BUILDINGS:
        if (current.camera, current.zoom) != (observed.camera, observed.zoom):
            raise ActionCheckError("view_changed", "镜头已变化，请用新画面重新选营地落点。")
        if overlaps_resource_tiles(decision["point"], building, recent_resource_obstacles(current, samples)):
            raise ActionCheckError("recently_observed_resource_occupancy",
                                   "落点与最近看见的树木或矿物重叠，请另选空地或回查。")
    if grounding:
        if grounding.get("dropoff") and all(row["id"] != grounding["dropoff"]["id"]
                                            for row in finished_dropoffs(current, "food")):
            raise ValueError("农田指定的交粮点已不可用，请重选")
        if not footprint_clear(decision["point"], building, current, size, occupied_tiles(current)):
            raise ValueError("工具找到的占地已不再可确认，请重新观察该区域")
    cost = current.building_cost(decision["building"])
    if current.wood < cost:
        raise ActionCheckError("insufficient_wood", f"木材未达到建造预算，需要 {cost:g}，当前 {current.wood}")
    return 6 if reassign else 3


def local_activity(snapshot, point):
    center = min(snapshot.records("town_center").values(), default=None,
                 key=lambda unit: dist(point, unit["position"][:2]))
    workers = snapshot.records("worker").values()
    near = sum(worker["target"] >= 0 and dist(point, worker["position"][:2]) <= 12 for worker in workers)
    return dict(town_center=None if center is None else center["id"],
                town_center_tiles=None if center is None else round(dist(point, center["position"][:2]), 1),
                nearby_working_villagers=near)


def same_site(decision, previous):
    return previous is not None and all(decision[key] == previous[key] for key in ("building", "point"))


def workers_targeting(snapshot, source_ids):
    sources = {ident: snapshot.entities[ident]["position"] for ident in source_ids if ident in snapshot.entities}
    return sum(worker["target"] in sources
               and dist(worker["position"][:2], sources[worker["target"]][:2]) <= WORK_AREA_TILES
               for worker in snapshot.records("worker").values())


def site_context(decision, snapshot, size=None, placements=(), *, previous_review=None):
    point = decision["point"]
    context = dict(site_activity=local_activity(snapshot, point),
                   site_space=site_space(snapshot, point, decision["building"]),
                   site_wood_cost=snapshot.building_cost(decision["building"]), site_observed_game_s=snapshot.game_s)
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
        context["site_resource"]["source_ids"] = grounded["source_ids"]
        context["site_resource"]["stock"] = grounded.get("stock")
        context["site_resource"]["remaining"] = grounded.get("remaining_resource")
        context["site_resource"]["existing_dropoffs"] = grounded.get("existing_dropoffs", [])
        context["site_resource"]["workers_on_sources"] = workers_targeting(snapshot, grounded["source_ids"])
    anchor = snapshot.entities.get(decision["resource_id"])
    if decision["resource_id"] is None and "source_ids" not in grounded and same_site(decision, previous_review):
        previous_group = previous_review.get("site_resource") or {}
        reference = snapshot.entities.get(previous_group.get("anchor_id", previous_review["resource_id"]))
        if (reference is not None and reference["kind"] in RESOURCES.get(decision["building"], ())
                and reference[RESOURCE_QUANTITY[reference["kind"]]] > 0
                and (size is None or map_point_visible(reference["position"][:2], snapshot, size))):
            anchor = reference
            context["site_resource_status"] = "previous_area_rechecked"
    if (anchor is None and decision["building"] == "lumber_camp"
            and size is not None and "source_ids" not in grounded):
        anchor = min((row for row in snapshot.records("wood").values()
                      if row["wood"] > 0 and map_point_visible(row["position"][:2], snapshot, size)
                      and dist(point, row["position"][:2]) <= WORK_AREA_TILES),
                     key=lambda row: (dist(point, row["position"][:2]), row["id"]), default=None)
    if anchor is None:
        if decision["building"] in RESOURCES:
            context["site_resource_status"] = "estimated" if "source_ids" in grounded else "not_assessed"
    else:
        kind = anchor["kind"]
        group = [unit for unit in snapshot.records(kind).values() if unit[RESOURCE_QUANTITY[kind]] > 0
                 and dist(unit["position"][:2], anchor["position"][:2]) <= WORK_AREA_TILES
                 and (size is None or map_point_visible(unit["position"][:2], snapshot, size))]
        context.update(resource_position=list(anchor["position"][:2]),
                       visible_group=grounded.get("source_ids", sorted(unit["id"] for unit in group)))
        if group and "source_ids" not in grounded:
            proposed = [dist(point, unit["position"][:2]) for unit in group]
            stock = STOCKS[kind]
            existing, references = existing_delivery(snapshot, stock, [unit["position"][:2] for unit in group])
            context["site_resource"] = dict(stock=stock, anchor_id=anchor["id"], count=len(group),
                                            source_ids=context["visible_group"],
                                            remaining=sum(unit[RESOURCE_QUANTITY[kind]] for unit in group),
                                            workers_on_sources=workers_targeting(snapshot, context["visible_group"]),
                                            nearest_tiles=round(min(proposed), 1),
                                            median_tiles=round(median(proposed), 1),
                                            existing_median_tiles=None if existing is None else round(existing, 1),
                                            existing_dropoffs=references)
    group = context.get("site_resource")
    if group:
        served = {row["id"] for row in group["existing_dropoffs"]}
        group["confirmed_dropoffs"] = [
            dict(id=row["structure_id"], **row["delivery"]) for row in placements
            if row.get("structure_id") in served and row.get("delivery")
            and row["delivery"]["resource"] == group["stock"]]
    return context


def refresh_dropoff_review(review, snapshot, size, samples):
    """Invalidate consent when the evidence about the same resource area's delivery changes."""
    group = review.get("site_resource")
    if not group or not group.get("stock"):
        return None
    since = review.get("observed_game_s")
    if since is None or snapshot.game_s <= since:
        return None
    source_ids = set(group.get("source_ids", ()))
    if not source_ids:
        anchor_id = group.get("anchor_id") or review.get("resource_id")
        anchor = next((sample.entities[anchor_id] for sample in reversed(samples)
                       if sample.game_s <= since and anchor_id in sample.entities), None)
        if anchor:
            source_ids = {row["id"] for row in snapshot.records(anchor["kind"]).values()
                          if dist(row["position"][:2], anchor["position"][:2]) <= WORK_AREA_TILES}
    sources = [row for ident in source_ids if (row := snapshot.entities.get(ident))
               and map_point_visible(row["position"][:2], snapshot, size)
               and (complete(row) if row["kind"] == "farm" else row[RESOURCE_QUANTITY[row["kind"]]] > 0)]
    if not sources:
        return None
    points = [row["position"][:2] for row in sources]
    stock = group["stock"]
    existing, dropoffs = existing_delivery(snapshot, stock, points)
    prior_ids = {row["id"] for row in group.get("existing_dropoffs", ())}
    new_ids = {row["id"] for row in dropoffs} - prior_ids
    confirmed = {row["id"] for row in group.get("confirmed_dropoffs", ())}
    start = max(since, snapshot.game_s - DELIVERY_HISTORY_GAME_S)
    recent = [sample for sample in samples if start <= sample.game_s < snapshot.game_s] + [snapshot]
    deliveries = []
    for row in dropoffs:
        if row["id"] in confirmed:
            continue
        evidence = deposit(recent, snapshot.entities[row["id"]], stock, since,
                           source_ids=source_ids, newest_first=True)
        if evidence:
            deliveries.append(dict(id=row["id"], worker_id=evidence["worker_id"], game_s=evidence["game_s"]))
    if not new_ids and not deliveries:
        return None
    proposed = round(median(dist(point, review["point"]) for point in points), 1)
    return dict(building=review["building"], point=review["point"], stock=stock, visible_sources=len(sources),
                existing_dropoffs=dropoffs, confirmed_deliveries=deliveries,
                existing_median_tiles=round(existing, 1), proposed_median_tiles=proposed,
                median_tiles_saved=round(existing - proposed, 1), replaces_game_s=since)


def resource_options(decision, report):
    group = decision.get("site_resource") or {}
    stock = group.get("stock") or STOCKS.get(decision.get("resource"))
    compatible = {STOCKS[kind] for kind in RESOURCES.get(decision["building"], ())}
    anchor = decision.get("resource_position") or (decision.get("site_grounding") or {}).get("region") or decision["point"]
    options = []
    for kind, resource in report.items():
        if kind not in compatible or (stock is not None and kind != stock):
            continue
        for site in resource["sites"]:
            if dist(site["tile"], anchor) <= WORK_AREA_TILES or site["state"] not in ("visible", "recheck", "unreviewed"):
                continue
            if not (site.get("build_anchor") or site.get("camera_action")):
                continue
            options.append(dict(site, stock=kind))
    return options


def build_site_review(decision, *, resource_report=None):
    """Evaluate placement constraints and flag tradeoffs for review."""
    group = decision.get("site_resource")
    activity = decision["site_activity"]
    space = decision["site_space"]
    farm_delivery = decision.get("site_dropoff")
    checks = []
    blocked_by = None
    if space["resources"] or any(row["overlaps"] for row in space["neighbors"]):
        checks.append("possible_footprint_overlap")
    if decision["building"] in (*BASE_BUILDINGS, "lumber_camp", "mining_camp") and space["tight_food_edge"]:
        checks.append("tight_food_area_edge")
    layout = decision.get("site_layout")
    if layout and layout["food_work_tiles"]:
        checks.append("near_active_food_work")
    if layout and layout["farm_space_tiles"]:
        checks.append("uses_farm_space")
    if farm_delivery and farm_delivery["gap_tiles"] >= 2:
        checks.append("farm_far_from_dropoff")
    if (decision["building"] == "mill"
            and any(row["kind"] == "town_center" and row["gap_tiles"] < 1 for row in space["neighbors"])):
        checks.append("mill_tight_to_town_center")
    if (decision["building"] == "lumber_camp" and "visible_group" in decision
            and len(decision["visible_group"]) < MIN_FOREST_TREES):
        checks.append("small_tree_group")
        old_distance = group.get("existing_median_tiles") if group else None
        if (old_distance is not None and old_distance <= WORK_AREA_TILES) or space["tight_food_edge"]:
            checks.append("small_wood_group_with_nearby_dropoff" if old_distance is not None
                          and old_distance <= WORK_AREA_TILES else "small_wood_group_at_food_edge")
        if old_distance is not None and old_distance <= WORK_AREA_TILES:
            town_center_sources = sum(row["nearest_for_sources"] for row in group.get("existing_dropoffs", ())
                                      if row["kind"] == "town_center")
            if town_center_sources >= group["count"]:
                blocked_by = "sparse_wood_near_town_center"
                checks.append(blocked_by)
    if group and group["nearest_tiles"] > 4.5:
        checks.append("far_from_resource_group")
    if group and group["existing_median_tiles"] is not None and group["median_tiles"] >= group["existing_median_tiles"]:
        checks.append("does_not_shorten_dropoff")
    if group and any(row["id"] == neighbor["id"] and row["kind"] == decision["building"]
                     and neighbor["gap_tiles"] == 0 and not neighbor["overlaps"]
                     for row in group.get("existing_dropoffs", ()) for neighbor in space["neighbors"]):
        checks.append("adjacent_dropoff_serves_same_area")
    if (decision["resource_id"] is None and activity["town_center_tiles"] is not None
            and activity["town_center_tiles"] > 20 and activity["nearby_working_villagers"] < 2):
        checks.append("far_from_current_economy")
    if decision["building"] == "lumber_camp" and decision.get("site_resource_status") == "not_assessed":
        checks.append("no_confirmed_wood_at_site")
    if not checks:
        return None
    review = dict(building=decision["building"], point=decision["point"], resource_id=decision["resource_id"],
                  wood_cost=decision.get("site_wood_cost"), observed_game_s=decision.get("site_observed_game_s"),
                  blocked_by=blocked_by,
                  checks=checks, requires_confirmation=(farm_delivery is not None
                                                        and farm_delivery["gap_tiles"] > WORK_AREA_TILES)
                  or any(check in checks for check in (
                      "possible_footprint_overlap", "small_wood_group_with_nearby_dropoff",
                      "small_wood_group_at_food_edge", "mill_tight_to_town_center", "no_confirmed_wood_at_site",
                      "does_not_shorten_dropoff", "near_active_food_work", "adjacent_dropoff_serves_same_area")),
                  site_activity=activity, site_resource=group, site_space=space,
                  site_dropoff=farm_delivery, site_grounding=decision.get("site_grounding"), site_layout=layout,
                  resource_options=resource_options(decision, resource_report or {}))
    return review


def needs_site_review(review, previous, accept_tradeoff):
    if review.get("blocked_by") or not accept_tradeoff or not same_site(review, previous):
        return True
    if set(review["checks"]) - set(previous["checks"]):
        return True
    previous_stock = (previous.get("site_resource") or {}).get("stock")
    current_stock = (review.get("site_resource") or {}).get("stock")
    if previous_stock != current_stock:
        return True
    previous_ids = {row["id"] for row in (previous.get("site_resource") or {}).get("existing_dropoffs", ())}
    current_ids = {row["id"] for row in (review.get("site_resource") or {}).get("existing_dropoffs", ())}
    if previous_ids != current_ids:
        return True
    if "possible_footprint_overlap" not in review["checks"]:
        return False
    return (previous["resource_id"] != review["resource_id"]
            or (previous.get("site_grounding") or {}).get("site") != (review.get("site_grounding") or {}).get("site"))
