"""Shared validation and site feedback for AoE2 map actions."""

from collections import Counter
from math import dist
from statistics import median

from ..trials.build_evidence import STOCKS, complete, deposit
from .building_space import delivery_distances, delivery_occupancy, farm_dropoff, finished_dropoffs
from .building_space import footprint_bounds, footprint_relation, footprint_tiles, site_space
from .build_site import BASE_BUILDINGS, EXTRA_OCCUPANCY_BUILDINGS, MAX_EDGE_TILES, area_anchor, base_layout
from .build_site import farm_view_error, footprint_clear
from .build_site import build_footprint_conflict, redundant_dropoff_error, resource_grounding
from .dropoff_conflict import dropoff_conflict_check
from .build_site import layout_for_point, nearby_farm_points, occupied_tiles, overlaps_resource_tiles, recent_resource_obstacles
from .action_feedback import ActionCheckError
from .worker_queue import bind_worker_queue
from ..bridge.xs_bridge import LABELS, RESOURCES, command_verb, worker_dispatch_state
from ..observation.game_observation import RESOURCE_QUANTITY, entity_in_playfield, map_point_visible
from ..observation.site_review import site_review_key
from ..observation.work_area import (
    DELIVERY_HISTORY_GAME_S, MIN_FOREST_TREES, MIN_LUMBER_CAMP_TREES, WORK_AREA_TILES, connected_trees,
)


REJECTIONS = {
    3: "XS 拒绝了单位或资源命令。依据当前可见对象和闲置状态重新选择。",
    5: "游戏引擎拒绝建筑下令。请重新查看地形、落点、占地和可达性。",
    6: "XS 未通过执行前检查。重新核对空闲村民和画面内坐标。",
    8: "游戏当前木材不足，补足再决定是否建造。",
    14: "XS 未确认目标是镜头范围内已完工的己方农田，或农田派工人数超过一名。",
    15: "XS 未确认农田派工的村民属于己方且当前可调动。",
    19: "追加前，村民已不再执行这项施工。请按新观察决定采集安排。",
}

LOCAL_VILLAGER_TRAVEL_TILES = 34


def require_available_worker(actor, observed, current, reassign):
    for snapshot in (observed, current):
        state = worker_dispatch_state(snapshot.entities.get(actor))
        if state == "idle" or (state == "requires_reassign" and reassign):
            continue
        if state == "unavailable":
            message = f"村民 {actor} 在游戏 {snapshot.game_s} 秒的校验观察中不可用，请从新观察里选人。"
        elif state == "building":
            message = f"村民 {actor} 正在施工，请等其完工或另选人。"
        else:
            message = (f"村民 {actor} 未确认空闲。"
                       "如果确定要调动这名村民，请附 reassign:true。")
        raise ActionCheckError("worker_unavailable", message,
                               details={"worker": {"id": actor, "state": state, "game_s": snapshot.game_s}})


def require_available_workers(actors, observed, current, reassign, *, already_targeted=()):
    failures = []
    for actor in actors:
        try:
            require_available_worker(actor, observed, current, reassign)
        except ActionCheckError as error:
            failures.append(error)
    if failures:
        details = dict(failures[0].details, workers=[error.details["worker"] for error in failures])
        if already_targeted:
            details["already_targeted"] = list(already_targeted)
        raise ActionCheckError("worker_unavailable", " ".join(map(str, failures)), details=details)


def check_villager_travel(decision, snapshot, point, *, start=None, starts=None):
    if decision.get("allow_long_travel") is True:
        return
    if starts is None:
        starts = {worker: start if start is not None else snapshot.entities[worker]["position"]
                  for worker in decision["actors"]}
    travel = {worker: round(dist(origin[:2], point[:2]), 1) for worker, origin in starts.items()}
    distant = {worker: tiles for worker, tiles in travel.items() if tiles > LOCAL_VILLAGER_TRAVEL_TILES}
    if distant:
        body = "、".join(f"{worker} 距目标 {tiles:g} 格" for worker, tiles in distant.items())
        raise ActionCheckError("long_villager_travel",
                               f"{body}（直线估计）。请核对村民实际位置并考虑附近目标。"
                               "若确实要远距离转场，说明用途并附 allow_long_travel:true。",
                               details={"worker_travel_tiles": distant})


def map_command(decision, observed, current, size, *, samples=(), placements=(), queue_predecessor=None):
    if decision["action"] == "scout":
        scout = current.records("scout").get(decision["target"])
        if scout is None:
            raise ValueError("本轮指定的斥候已不可用")
        if not map_point_visible(decision["point"], observed, size):
            raise ValueError("斥候落点超出本帧地图网格，请选当前画面内的一段")
        if dist(scout["position"][:2], decision["point"]) < 1.5:
            raise ValueError("斥候已在该点附近，请选另一个点")
        return command_verb("scout")
    if decision["action"] == "camera" and decision.get("site"):
        if any(abs(value - center) > 17 for value, center in zip(decision["point"], current.camera)):
            raise ActionCheckError("site_out_of_reach", "该地点离当前镜头太远，请先向它所在方向移一段")
        return command_verb("camera")
    if decision["action"] == "camera" and decision["target"] >= 0:
        target = current.entities.get(decision["target"])
        original = observed.entities.get(decision["target"])
        if original and original["kind"] == "scout":
            raise ActionCheckError("scout_camera_disabled", "斥候独立探路。请使用固定地点切镜头。")
        if target and original and target["kind"] == original["kind"] == "town_center":
            return command_verb("camera")
        if not target or any(abs(value - center) > 17 for value, center in zip(decision["point"], current.camera)):
            raise ValueError("目标离当前镜头太远，请先向它所在方向移一段")
        return command_verb("camera")
    if (decision["action"] == "build" and decision["building"] == "farm"
            and current.farm_available is False):
        raise ValueError("游戏报告本局当前无法建造农田。")
    if decision["action"] == "build" and current.buildable_castle_buildings.get(decision["building"]) is False:
        raise ActionCheckError("building_unavailable", "游戏报告当前时代或前置尚未开放这类建筑。")
    if (decision["action"] == "camera" and decision.get("direction")
            and (current.camera, current.zoom) != (observed.camera, observed.zoom)):
            raise ActionCheckError("view_changed", "视野已变化，请用新画面选择方向")
    if not map_point_visible(decision["point"], observed, size):
        if decision["action"] == "build" and decision["building"] == "farm":
            raise farm_view_error(observed, decision["point"])
        raise ActionCheckError("point_outside_view", "坐标在可确认地面之外，先用 camera 和目标的资源ID移到中央，再选落点")
    if decision["action"] == "camera":
        return command_verb("camera")
    actor = decision["actors"][0]
    reassign = decision.get("reassign", False)
    queued = decision.get("queue", False)
    origin = None
    if queued:
        origin = bind_worker_queue(decision, current, queue_predecessor)
    else:
        require_available_worker(actor, observed, current, reassign)
    check_villager_travel(decision, current, decision["point"], start=origin)
    if decision["resource_id"] is not None:
        anchor = current.entities.get(decision["resource_id"])
        if not anchor or anchor["kind"] != decision["resource"]:
            raise ActionCheckError("target_unavailable", "该资源已离开当前视野")
        if anchor[RESOURCE_QUANTITY[anchor["kind"]]] <= 0:
            raise ActionCheckError("resource_depleted", "选址依赖的资源已耗尽，请重新观察该区域")
    grounding = decision.get("site_grounding")
    building = decision["building"]
    if building in EXTRA_OCCUPANCY_BUILDINGS and (current.camera, current.zoom) != (observed.camera, observed.zoom):
        raise ActionCheckError("view_changed", "镜头已变化，请用新画面重新选营地落点。")
    if conflict := build_footprint_conflict(current, decision, placements):
        raise conflict
    if building in EXTRA_OCCUPANCY_BUILDINGS and overlaps_resource_tiles(
            decision["point"], building, recent_resource_obstacles(current, samples)):
        raise ActionCheckError("recently_observed_resource_occupancy",
                               "落点与最近看见的树木或矿物重叠，请另选空地或回查。")
    if samples and grounding and (source_ids := grounding.get("source_ids")):
        sources = current_bound_sources(decision, current, size)
        if len(sources) == len(source_ids):
            check = dropoff_conflict_check(building, sources, current, size, samples,
                                           delivery_occupancy(current, placements))
            if check and (duplicate := check(decision["point"])):
                raise redundant_dropoff_error(duplicate)
    if grounding and not grounding.get("explicit_point"):
        if grounding.get("dropoff") and all(row["id"] != grounding["dropoff"]["id"]
                                            for row in finished_dropoffs(current, "food")):
            raise ValueError("农田指定的交粮点已不可用，请重选")
        if not footprint_clear(decision["point"], building, current, size, occupied_tiles(current, placements)):
            raise ValueError("工具找到的占地已不再可确认，请重新观察该区域")
    cost = current.building_cost(decision["building"])
    if current.wood < cost:
        raise ActionCheckError("insufficient_wood", f"木材未达到建造预算，需要 {cost:g}，当前 {current.wood}")
    return command_verb("build", reassign=reassign, queue=queued)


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


def current_bound_sources(decision, snapshot, size):
    ids = decision["site_grounding"]["source_ids"]
    sources = []
    depleted = 0
    for ident in ids:
        row = snapshot.entities.get(ident)
        if row is None or (size is not None and not entity_in_playfield(row, snapshot, size)):
            continue
        if row["kind"] == "farm":
            if complete(row):
                sources.append(row)
        elif row[RESOURCE_QUANTITY[row["kind"]]] > 0:
            sources.append(row)
        else:
            depleted += 1
    if sources:
        return sources
    if ids and depleted == len(ids):
        raise ActionCheckError("resource_depleted", "原先绑定的资源均已确认耗尽，请重新观察这片区域或另选服务区。")
    raise ActionCheckError("site_resources_unconfirmed", "新画面暂未确认所选服务区的资源。请回查原区域。",
                           details={"region": decision["site_grounding"]["region"], "source_ids": ids})


def recheck_build_binding(decision, snapshot, size):
    """Reuse the resolved sources rather than interpreting a work-area alias again."""
    ground = decision.get("site_grounding") or {}
    if "source_ids" not in ground:
        return
    sources = current_bound_sources(decision, snapshot, size)
    anchor = next((row for row in sources if row["id"] == decision["resource_id"]), None)
    if anchor is None:
        anchor = area_anchor(ground["region"], sources, snapshot.entities)
        decision.update(resource_id=anchor["id"] if anchor else None,
                        resource=anchor["kind"] if anchor else None)
    if decision["building"] == "lumber_camp" and (
        anchor is None or len(connected_trees(sources, anchor)) < MIN_LUMBER_CAMP_TREES
    ):
        raise ActionCheckError("woodline_unconfirmed", "执行前的新观察未能确认原先绑定的连片树林，请回查该资源区。",
                               details={"region": ground["region"], "source_ids": ground["source_ids"]})


def same_area_dropoffs(snapshot, building, group, construction, occupied):
    source_ids = set(group["source_ids"])
    points = [snapshot.entities[ident]["position"][:2] for ident in sorted(source_ids)]
    existing = [distances for row in finished_dropoffs(snapshot, group["stock"])
                if (distances := delivery_distances(footprint_bounds(row["position"], row["kind"]), points, occupied))]
    nearest = [min(distances) for distances in zip(*existing)] if existing else [float("inf")] * len(points)
    refs = {row["id"]: row["nearest_for_sources"] for row in group["existing_dropoffs"]}
    buildings = {}
    for site in construction:
        if (site["building"] != building or site["state"] == "no_foundation_seen"
                or source_ids.isdisjoint(site.get("service_source_ids", ()))):
            continue
        ident = site.get("structure_id")
        if ident is None:
            if site["state"] == "sent_pending":
                buildings[tuple(site["point"])] = dict(state="sent_pending", point=site["point"],
                                                       relation="recorded_service_area")
        elif ident in snapshot.entities:
            row = snapshot.entities[ident]
            buildings[ident] = dict(id=ident, state="completed" if complete(row) else "foundation_seen",
                                    point=list(row["position"][:2]), relation="recorded_service_area")
    for row in snapshot.records(building).values():
        ident = row["id"]
        if ident in buildings:
            continue
        point = row["position"][:2]
        if complete(row):
            if ident in refs:
                buildings[ident] = dict(id=ident, state="completed", point=list(point), relation="nearest_completed")
        elif any(distance <= baseline for distance, baseline in zip(
                delivery_distances(footprint_bounds(point, building), points, occupied), nearest)):
            buildings[ident] = dict(id=ident, state="foundation_seen", point=list(point),
                                    relation="potential_service_area")
    summaries = []
    for row in buildings.values():
        distances = delivery_distances(footprint_bounds(row["point"], building), points, occupied)
        summary = dict(row, median_tiles=round(median(distances), 1) if distances else None)
        if row.get("id") in refs:
            summary["nearest_for_sources"] = refs[row["id"]]
        summaries.append(summary)
    return summaries


def site_context(decision, snapshot, size=None, placements=(), *, previous_review=None, construction=None):
    point = decision["point"]
    context = dict(site_activity=local_activity(snapshot, point),
                   site_space=site_space(snapshot, point, decision["building"], placements),
                   site_wood_cost=snapshot.building_cost(decision["building"]), site_observed_game_s=snapshot.game_s)
    if decision.get("service_area_unbound"):
        existing = min(finished_dropoffs(snapshot, "food"),
                       key=lambda row: (dist(point, row["position"][:2]), row["id"]), default=None)
        if size is not None:
            mill = dict(id=None, kind="mill", position=point)
            occupied = occupied_tiles(snapshot, placements) | footprint_tiles(footprint_bounds(point, "mill"))
            example = next(nearby_farm_points(mill, snapshot, size, occupied), None)
            context["farm_space_example"] = list(example) if example is not None else None
        return dict(context, site_resource_status="no_declared_service_area",
                    nearest_food_dropoff=None if existing is None else
                    dict(id=existing["id"], kind=existing["kind"],
                         straight_tiles=round(dist(point, existing["position"][:2]), 1)))
    grounded = decision.get("site_grounding", {})
    if decision["building"] in BASE_BUILDINGS and size is not None:
        context["site_layout"] = grounded.get("layout") or layout_for_point(
            point, decision["building"], base_layout(snapshot, size, occupied_tiles(snapshot, placements)))
    if decision["building"] == "farm":
        dropoffs = [farm_dropoff(point, row) for row in finished_dropoffs(snapshot, "food")]
        selected = (grounded.get("dropoff") or {}).get("id")
        context["site_dropoff"] = min(dropoffs, key=lambda row: (row["id"] != selected, row["gap_tiles"],
                                                               row["straight_tiles"]), default=None)
    sources = current_bound_sources(decision, snapshot, size) if "source_ids" in grounded else ()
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
    elif "source_ids" not in grounded:
        kind = anchor["kind"]
        sources = [unit for unit in snapshot.records(kind).values() if unit[RESOURCE_QUANTITY[kind]] > 0
                   and dist(unit["position"][:2], anchor["position"][:2]) <= WORK_AREA_TILES
                   and (size is None or entity_in_playfield(unit, snapshot, size))]
        context["resource_position"] = list(anchor["position"][:2])
        context["visible_group"] = []
    if sources:
        occupied = delivery_occupancy(snapshot, placements)
        group = resource_grounding(decision["building"], point, sources, snapshot, occupied=occupied)
        group["remaining"] = group.pop("remaining_resource")
        if "region" in grounded:
            group["region"] = grounded["region"]
        group["count"] = len(sources)
        group["workers_on_sources"] = workers_targeting(snapshot, group["source_ids"])
        context.update(site_resource=group, visible_group=group["source_ids"])
        group["source_kinds"] = dict(Counter(snapshot.entities[ident]["kind"] for ident in group["source_ids"]))
        if anchor is not None and anchor["id"] in group["source_ids"]:
            context["resource_position"] = list(anchor["position"][:2])
            group["anchor_id"] = anchor["id"]
            group["anchor_tiles"] = round(dist(point, anchor["position"][:2]), 1)
        construction = placements if construction is None else construction
        group["same_area_buildings"] = same_area_dropoffs(snapshot, decision["building"], group, construction, occupied)
        served = {row["id"] for row in group["existing_dropoffs"]}
        served.update(row["id"] for row in group["same_area_buildings"] if row["state"] == "completed")
        group["confirmed_dropoffs"] = [
            dict(id=row["structure_id"], **row["delivery"]) for row in construction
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
    stock = group["stock"]
    comparison = resource_grounding(review["building"], review["point"], sources, snapshot)
    dropoffs = comparison["existing_dropoffs"]
    prior_ids = {row["id"] for row in group.get("existing_dropoffs", ())}
    new_ids = {row["id"] for row in dropoffs} - prior_ids
    if not new_ids:
        return None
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
    return dict(building=review["building"], point=review["point"], stock=stock, visible_sources=len(sources),
                existing_dropoffs=dropoffs, confirmed_deliveries=deliveries,
                remaining=comparison["remaining_resource"], distance_basis=comparison["distance_basis"],
                existing_median_tiles=comparison["existing_median_tiles"], proposed_median_tiles=comparison["median_tiles"],
                median_tiles_saved=comparison["median_tiles_saved"], replaces_game_s=since)


def resource_options(decision, report, *, snapshot=None, placements=()):
    group = decision.get("site_resource") or {}
    stock = group.get("stock") or STOCKS.get(decision.get("resource"))
    kinds = RESOURCES.get(decision["building"], ())
    compatible = {STOCKS[kind] for kind in kinds}
    selected_ids = set(group.get("source_ids", ())) | {decision.get("resource_id")}
    selected = {f"{LABELS[kind]}{ident}" for kind in kinds for ident in selected_ids}
    anchor = group.get("region") or decision.get("resource_position") or decision["point"]
    mill = decision["building"] == "mill"
    mill_bounds = footprint_bounds(decision["point"], "mill") if mill and snapshot else None
    occupied = delivery_occupancy(snapshot, placements) if mill_bounds is not None else None
    food_targets = {row["target"] for row in report.get("food", {}).get("ordinary_targets", ())} if mill else set()
    options = []
    for kind, resource in report.items():
        if kind not in compatible or (stock is not None and kind != stock):
            continue
        for site in resource["sites"]:
            candidate = site.get("build_anchor")
            mill_berries = mill and site.get("resource_kind") == "berries"
            if site["state"] not in ("visible", "recheck", "unreviewed") and not site.get("scout_action"):
                continue
            if candidate:
                if candidate in selected or selected_ids.intersection(site.get("source_ids", ())):
                    continue
            elif (not (site.get("camera_action") or site.get("scout_action"))
                  or (not mill_berries and dist(site["tile"], anchor) <= WORK_AREA_TILES)):
                continue
            option = dict({key: value for key, value in site.items() if key != "source_ids"}, stock=kind)
            if mill_bounds is not None and mill_berries:
                bushes = [row for ident in site.get("source_ids", ()) if f"{LABELS['berries']}{ident}" in food_targets
                          and (row := snapshot.entities.get(ident)) and row["kind"] == "berries" and row["food"] > 0]
                if bushes and len(bushes) == site["current_target_count"]:
                    delivery = resource_grounding("mill", decision["point"], bushes, snapshot, occupied=occupied)
                    option["mill_delivery_estimate"] = {key: delivery[key] for key in (
                        "distance_basis", "median_tiles", "existing_median_tiles", "median_tiles_saved", "existing_dropoffs")}
                    option["proposed_mill_delivery_tiles"] = delivery["median_tiles"]
                else:
                    distances = delivery_distances(mill_bounds, (site["tile"],), occupied)
                    option["proposed_mill_delivery_tiles"] = round(distances[0], 1) if distances else None
            options.append(option)
    return options


def build_site_review(decision, *, resource_report=None, snapshot=None, placements=()):
    """Evaluate placement constraints and flag tradeoffs for review."""
    group = decision.get("site_resource")
    report = resource_report or {}
    if group and group.get("region"):
        site = decision["site_grounding"].get("site")
        labels = {f"{LABELS[kind]}{ident}" for kind in RESOURCES[decision["building"]] for ident in group["source_ids"]}
        known_sites = report.get(group["stock"], {}).get("sites", ())
        history = next((item for item in known_sites if item["site"] == site), None)
        if history is None:
            history = next((item for item in known_sites if item.get("build_anchor") in labels), None)
        if history:
            group = dict(group, area_history={
                key: history[key] for key in ("site", "known_resources", "bushes_seen", "sighting_game_s",
                                              "last_seen_game_s", "last_seen_remaining", "camera_action")
                if key in history
            })
    activity = decision["site_activity"]
    space = decision["site_space"]
    farm_delivery = decision.get("site_dropoff")
    checks = []
    if space["resources"] or any(row["overlaps"] for row in space["neighbors"]):
        checks.append("possible_footprint_overlap")
    if space.get("passage_gaps"):
        checks.append("limited_passage_space")
    if space.get("reduced_access"):
        checks.append("reduced_access")
    if decision["building"] != "farm" and space.get("approach_tiles") == 0:
        checks.append("no_open_approach")
    if decision["building"] in (*BASE_BUILDINGS, "lumber_camp", "mining_camp") and space["tight_food_edge"]:
        checks.append("tight_food_area_edge")
    layout = decision.get("site_layout")
    if decision.get("service_area_unbound"):
        checks.append("unbound_mill_layout")
    if layout and layout["food_work_tiles"]:
        checks.append("near_active_food_work")
    if layout and layout["farm_space_tiles"]:
        checks.append("uses_farm_space")
    if farm_delivery and farm_delivery["gap_tiles"] >= 2:
        checks.append("farm_far_from_dropoff")
    if (decision["building"] == "lumber_camp" and "visible_group" in decision
            and len(decision["visible_group"]) < MIN_FOREST_TREES):
        checks.append("small_tree_group")
        if group and group.get("existing_dropoffs"):
            checks.append("small_wood_group_with_dropoff")
        if space["tight_food_edge"]:
            checks.append("small_wood_group_at_food_edge")
    if group and group["nearest_tiles"] > MAX_EDGE_TILES:
        checks.append("far_from_resource_group")
    saved = (group or {}).get("median_tiles_saved")
    if saved is not None and saved <= 0:
        checks.append("does_not_shorten_dropoff")
    if group and group.get("same_area_buildings"):
        checks.append("same_area_dropoff")
    if group and any(row["id"] == neighbor["id"] and row["kind"] == decision["building"]
                     and neighbor["gap_tiles"] == 0 and not neighbor["overlaps"]
                     for row in group.get("existing_dropoffs", ()) for neighbor in space["neighbors"]):
        checks.append("adjacent_dropoff_serves_same_area")
    if (decision["resource_id"] is None and activity["town_center_tiles"] is not None
            and activity["town_center_tiles"] > 20 and activity["nearby_working_villagers"] < 2):
        checks.append("far_from_current_economy")
    if decision["building"] == "lumber_camp" and decision.get("site_resource_status") == "not_assessed":
        checks.append("no_confirmed_wood_at_site")
    if not checks and not (group and group.get("region")):
        return None
    handpicked_farm_space = "uses_farm_space" in checks and not decision.get("site_grounding")
    review = dict(building=decision["building"], point=decision["point"], resource_id=decision["resource_id"],
                  wood_cost=decision.get("site_wood_cost"), observed_game_s=decision.get("site_observed_game_s"),
                  blocked_by=None,
                  checks=checks, requires_confirmation=(farm_delivery is not None
                                                        and farm_delivery["gap_tiles"] > WORK_AREA_TILES)
                  or handpicked_farm_space
                  or any(check in checks for check in (
                      "possible_footprint_overlap", "small_tree_group",
                      "small_wood_group_at_food_edge", "no_confirmed_wood_at_site",
                      "does_not_shorten_dropoff", "near_active_food_work", "adjacent_dropoff_serves_same_area",
                      "same_area_dropoff", "far_from_resource_group", "unbound_mill_layout",
                      "limited_passage_space", "reduced_access", "no_open_approach")),
                  site_activity=activity, site_resource=group, site_space=space,
                  site_dropoff=farm_delivery, site_grounding=decision.get("site_grounding"), site_layout=layout,
                  resource_options=resource_options(decision, report, snapshot=snapshot, placements=placements),
                  **({"unbound_purpose": decision["unbound_purpose"],
                      "nearest_food_dropoff": decision["nearest_food_dropoff"]}
                     if decision.get("service_area_unbound") else {}))
    if "farm_space_example" in decision:
        review["farm_space_example"] = decision["farm_space_example"]
    return review


def same_service_area(review, previous):
    current = review.get("site_resource") or {}
    old = previous.get("site_resource") or {}
    if current.get("stock") != old.get("stock") or not current.get("region") or not old.get("region"):
        return False
    return (dist(current["region"], old["region"]) <= WORK_AREA_TILES
            and not set(current["source_ids"]).isdisjoint(old["source_ids"]))


def overlapping_proposals(review, previous):
    if review["building"] != previous["building"]:
        return False
    _, overlaps = footprint_relation(footprint_bounds(review["point"], review["building"]),
                                     footprint_bounds(previous["point"], previous["building"]))
    return overlaps


def matching_site_review(review, candidates):
    """Bind a nearby retry only when it identifies one previously reviewed proposal."""
    matches = [candidate for candidate in candidates
               if overlapping_proposals(review, candidate) and same_service_area(review, candidate)]
    return matches[0] if len(matches) == 1 else None


def needs_site_review(review, previous, accept_tradeoff):
    if review.get("blocked_by") or not accept_tradeoff or previous is None:
        return True
    current_group = review.get("site_resource") or {}
    previous_group = previous.get("site_resource") or {}
    bound = bool(current_group.get("region") or previous_group.get("region"))
    if bound:
        if review["building"] != previous["building"] or not same_service_area(review, previous):
            return True
        if review["point"] != previous["point"]:
            if not overlapping_proposals(review, previous) or "possible_footprint_overlap" in review["checks"]:
                return True
    elif not same_site(review, previous):
        return True
    if (review.get("unbound_purpose") != previous.get("unbound_purpose")
            or review.get("nearest_food_dropoff") != previous.get("nearest_food_dropoff")):
        return True
    if set(review["checks"]) - set(previous["checks"]):
        return True
    previous_access = {(row["kind"], tuple(row["bounds"])): row["open_after"]
                       for row in (previous.get("site_space") or {}).get("reduced_access", ())}
    if any(row["open_after"] < previous_access.get((row["kind"], tuple(row["bounds"])), row["open_before"])
           for row in (review.get("site_space") or {}).get("reduced_access", ())):
        return True
    if previous_group.get("stock") != current_group.get("stock"):
        return True
    previous_ground = previous.get("site_grounding") or {}
    current_ground = review.get("site_grounding") or {}
    if not bound and (previous_ground.get("site") != current_ground.get("site")
            or (current_ground.get("site") is not None and "source_ids" in current_ground
                and previous_ground.get("region") != current_ground.get("region"))):
        return True
    if not bound and current_group and current_ground.get("site") is None:
        if previous_group.get("anchor_id", previous["resource_id"]) != current_group.get("anchor_id", review["resource_id"]):
            return True
    previous_ids = {row["id"] for row in previous_group.get("existing_dropoffs", ())}
    current_ids = {row["id"] for row in current_group.get("existing_dropoffs", ())}
    if previous_ids != current_ids:
        return True
    def buildings(group):
        return {(row.get("id"), row["state"], tuple(row["point"])) for row in group.get("same_area_buildings", ())}

    if buildings(current_group) != buildings(previous_group):
        return True
    if "possible_footprint_overlap" not in review["checks"]:
        return False
    return previous["resource_id"] != review["resource_id"]


def assess_build_site(decision, request, snapshot, size, placements, construction, known_reviews, *, resource_report):
    """Evaluate placement and any existing review without recording a new approval."""
    previous = known_reviews.get(site_review_key(decision))
    decision.update(site_context(decision, snapshot, size, placements, previous_review=previous,
                                 construction=construction))
    review = build_site_review(decision, resource_report=resource_report, snapshot=snapshot, placements=placements)
    bound = "source_ids" in (decision.get("site_grounding") or {})
    confirmation = request.get("accept_site_tradeoff")
    accepts = (confirmation == decision["unbound_purpose"] if decision.get("service_area_unbound")
               else confirmation is True)
    if review and bound and accepts and previous is None:
        previous = matching_site_review(review, known_reviews.values())
    requires_review = bool(review and (review["requires_confirmation"] or (bound and accepts)))
    blocked = requires_review and needs_site_review(review, previous, accepts)
    if review and not blocked:
        decision["site_review_accepted" if requires_review else "site_advice"] = review["checks"]
    if previous is not None and not blocked:
        decision["site_review_reference"] = {key: previous[key] for key in ("building", "point", "observed_game_s")
                                             if key in previous}
    return review, previous, blocked
