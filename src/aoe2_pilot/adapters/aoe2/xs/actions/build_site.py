"""Find a construction footprint in the area the model chose."""

from collections import Counter
from math import dist, floor
from statistics import median

from ..trials.build_evidence import STOCKS, complete
from .building_space import DELIVERY_DISTANCE_BASIS, FOOD_BUILDINGS, FOOTPRINT_WIDTHS, MIN_TOWN_CENTER_DROPOFF_GAP_TILES
from .building_space import OBSTACLE_QUANTITY, STATIONARY_RESOURCES, nearest_town_center_gap
from .building_space import access_layout, farm_dropoff, finished_dropoffs, footprint_tiles, placement_geometry, placed_footprints
from .building_space import delivery_distances, delivery_occupancy
from .building_space import existing_delivery, footprint_bounds, footprint_obstacles, footprint_relation
from .building_space import site_space
from ..bridge.xs_bridge import CASTLE_BUILDINGS, RESOURCES
from .action_protocol import entity_reference, parse_decision
from .action_feedback import ActionCheckError
from .dropoff_conflict import dropoff_conflict_check
from ..observation.game_observation import RESOURCE_QUANTITY, entity_in_playfield, map_point_visible
from ..observation.resource_report import referenced_site
from ..observation.resource_sites import RESOURCE_RECOVERY_FIELDS
from ..observation.work_area import MIN_LUMBER_CAMP_TREES, WORK_AREAS, WORK_AREA_TILES, connected_trees


AREA_BUILDINGS = {site: building for site, building in WORK_AREAS.values()}
AREA_RESOURCES = {"lumber_camp": ("wood",), "mill": ("food",), "mining_camp": ("gold", "stone")}
BASE_BUILDINGS = {"house", "barracks", *CASTLE_BUILDINGS}
MAX_EDGE_TILES = 4.5
VIEW_REACH_TILES = 17
FAILED_SITE_REVIEW_GAME_S = 45
EXTRA_OCCUPANCY_BUILDINGS = {"lumber_camp", "mining_camp"}
RECENT_RESOURCE_OBSTACLE_GAME_S = 30
STATIC_RESOURCE_OBSTACLES = {"wood", "gold", "stone"}


def occupied_tiles(snapshot, placements=()):
    occupied = {tile for row in placed_footprints(snapshot, placements) for tile in footprint_tiles(row["bounds"])}
    occupied.update(tuple(map(floor, row["position"][:2])) for row in snapshot.entities.values()
                    if row["kind"] in OBSTACLE_QUANTITY and row[OBSTACLE_QUANTITY[row["kind"]]] > 0)
    return occupied


def footprint_clear(point, building, snapshot, size, occupied):
    left, top, right, bottom = footprint_bounds(point, building)
    tiles = [(x, y) for x in range(left, right) for y in range(top, bottom)]
    return all(x >= 1 and y >= 1 and (x, y) not in occupied
               and map_point_visible((x + 0.5, y + 0.5), snapshot, size) for x, y in tiles)


def recent_resource_obstacles(snapshot, samples):
    """Remember stationary obstacles that were visible recently, even after LOS changes."""
    latest = {}
    for sample in reversed(samples):
        if sample.game_s > snapshot.game_s:
            continue
        if snapshot.game_s - sample.game_s > RECENT_RESOURCE_OBSTACLE_GAME_S:
            break
        for ident, row in sample.entities.items():
            if row["kind"] in STATIC_RESOURCE_OBSTACLES and ident not in snapshot.entities:
                latest.setdefault(ident, row)
    return {tuple(map(floor, row["position"][:2])) for row in latest.values()
            if row[OBSTACLE_QUANTITY[row["kind"]]] > 0}


def overlaps_resource_tiles(point, building, tiles):
    left, top, right, bottom = footprint_bounds(point, building)
    return any((x, y) in tiles for x in range(left, right) for y in range(top, bottom))


def build_footprint_conflict(snapshot, decision, placements=()):
    building, point = decision["building"], decision["point"]
    blockers = [row for row in footprint_obstacles(snapshot, point, building)
                if row["kind"] in STATIONARY_RESOURCES]
    if blockers:
        return ActionCheckError(
            "resource_footprint_occupied", "拟建占地与当前已确认的可采资源重叠，指令未发送。",
            details={"footprint_blockers": blockers})
    bounds = footprint_bounds(point, building)
    footprints = placed_footprints(snapshot, placements)
    blockers = [row for row in footprints if footprint_relation(bounds, row["bounds"])[1]]
    if blockers:
        return ActionCheckError(
            "building_footprint_occupied", "拟建占地与已有建筑、地基或等待确认的占地重叠，指令未发送。",
            details={"footprint_blockers": blockers})
    if building in RESOURCES:
        gap, center = nearest_town_center_gap(bounds, (row for row in footprints if row["kind"] == "town_center"))
        minimum = MIN_TOWN_CENTER_DROPOFF_GAP_TILES
        if gap < minimum:
            gap = round(gap, 1)
            return ActionCheckError(
                "resource_building_too_close_to_town_center",
                f"资源建筑不能建得这么近。拟建占地与城镇中心 T{center} 的边缘相隔 {gap:g} 格，至少需要 {minimum} 格。"
                "请重选落点。建造指令未发送。",
                details={"town_center_spacing": dict(town_center_id=center, gap_tiles=gap, minimum_gap_tiles=minimum)})
    return None


def nearby_points(center, radius, offset):
    cx, cy = map(floor, center)
    for x in range(cx - radius, cx + radius + 1):
        for y in range(cy - radius, cy + radius + 1):
            yield x + offset, y + offset


def nearby_farm_points(dropoff, snapshot, size, occupied):
    """Find clear farm footprints near a real or proposed food drop-off."""
    for point in nearby_points(dropoff["position"][:2], WORK_AREA_TILES, 0.5):
        if farm_dropoff(point, dropoff)["gap_tiles"] <= 1 and footprint_clear(point, "farm", snapshot, size, occupied):
            yield point


def base_layout(snapshot, size, occupied):
    """Find usable space for future farms and tile positions near current food work."""
    farm_tiles = set()
    for dropoff in finished_dropoffs(snapshot, "food"):
        for point in nearby_farm_points(dropoff, snapshot, size, occupied):
            farm_tiles.update(footprint_tiles(footprint_bounds(point, "farm")))
    food_work = set()
    for worker in snapshot.records("worker").values():
        target = snapshot.entities.get(worker["target"], {})
        if target.get("kind") in {"farm", "berries", "livestock", "hunt"} or worker.get("food", 0) > 0:
            x, y = map(floor, worker["position"][:2])
            food_work.update(((x, y), (x - 1, y), (x + 1, y), (x, y - 1), (x, y + 1)))
    return occupied, farm_tiles, food_work


def layout_for_point(point, building, layout):
    occupied, farm_tiles, food_work = layout
    left, top, right, bottom = footprint_bounds(point, building)
    footprint = footprint_tiles((left, top, right, bottom))
    margin = {(x, y) for x in range(left - 1, right + 1) for y in range(top - 1, bottom + 1)} - footprint
    return dict(food_work_tiles=len(footprint & food_work), farm_space_tiles=len(footprint & farm_tiles),
                crowded_edge_tiles=len(margin & occupied))


def passage_risk(geometry, building):
    affected = geometry["reduced_access"]
    gaps = geometry.get("passage_gaps", ())
    return (building != "farm" and geometry["approach_tiles"] == 0,
            sum(row["open_after"] == 0 for row in affected), len(affected), bool(gaps),
            sum(row["gap_tiles"] == 0 for row in gaps))


def service_area_option(area, *, infer_recheck=True):
    option = {key: area[key] for key in ("site", "tile", "state", "resource_kind", "build_anchor",
                                        "known_resources", "current_target_count", "can_bind_lumber_camp",
                                        *RESOURCE_RECOVERY_FIELDS)
              if key in area}
    if (infer_recheck and not (option.get("scout_action") or option.get("scout_state"))
            and area.get("state") in (None, "reviewed_no_current_target")
            and (area.get("camera_reachable") or area.get("toward"))):
        option["camera_action"] = dict(action="camera", site=area["site"])
    return option


def redundant_dropoff_error(comparison, known_sites=(), *, stage=None):
    ids = {row["id"] for row in comparison["sources"]}
    options = [service_area_option(area, infer_recheck=False) for _, area in known_sites
               if ids.isdisjoint(area.get("source_ids", ()))
               and (area.get("build_anchor") or area.get("camera_action") or area.get("scout_action"))]
    details = {"redundant_dropoff": comparison}
    if options:
        details["resource_options"] = options
    return ActionCheckError(
        "redundant_resource_dropoff",
        f"所选资源区近期已向 {comparison['existing_dropoff']} 交付。逐个比较可用交付格后，"
        "这个落点对所选资源均未缩短交付距离，也未发现附近其他资源会受益。"
        "请重选落点或服务区。建造指令未发送。",
        stage=stage, details=details)


def lumber_area_rejection(reason, message, known_sites, *, site=None, anchor_id=None, details=None):
    options = []
    details = dict(details or {}, selected_site=site)
    details["can_bind_lumber_camp"] = False
    rejected_anchor = f"W{anchor_id}" if anchor_id is not None else None
    for _, area in known_sites:
        option = service_area_option(area, infer_recheck=False)
        if area["site"] == site or (rejected_anchor and option.get("build_anchor") == rejected_anchor):
            option.pop("build_anchor", None)
            option["can_bind_lumber_camp"] = False
        if area["site"] == site and (option.get("scout_action") or option.get("scout_state")):
            details.pop("camera_action", None)
            details.update({key: option[key] for key in ("tile", "state", *RESOURCE_RECOVERY_FIELDS)
                            if key != "camera_action" and key in option})
            continue
        if option.get("build_anchor") or option.get("camera_action") or option.get("scout_action"):
            options.append(option)
    visible_sites = [option["site"] for option in options if option.get("build_anchor")]
    details["resource_options"] = options
    can_recheck = bool(details.get("camera_action")) or any(option.get("camera_action") for option in options)
    if visible_sites:
        message += f"本轮可绑定的林区编号有 {'、'.join(visible_sites)}，可填入 site。"
    if details.get("scout_action"):
        message += "所选林区已回查，当前未确认可绑定的连片树林。可直接提交 scout_action 派单位过去补视野。"
    elif details.get("scout_state") == "recently_dispatched":
        message += "已有单位向所选林区补视野，可等新观察。"
    elif details.get("scout_state") == "no_available_move":
        message += "所选林区已回查，本轮没有可用的补视野动作。"
    elif any(option.get("scout_action") for option in options):
        message += "可从 resource_options 选择 scout_action 派单位补视野。"
    elif can_recheck:
        message += "可原样提交回执里的 camera_action 回查，再用新观察确认林区。"
    elif not visible_sites:
        message += "当前需要先补视野。看到可确认的连片树林后，再决定是否建造。"
    return ActionCheckError(reason, message, stage="site_resolution", details=details)


def working_area(work_areas, site):
    return next((area for main in work_areas.values() for area in (main, main.get("other_area"))
                 if area and area["site"] == site), None)


def resource_area(building, site, anchor_id, targets, snapshot, size, work_areas, known_sites=()):
    kinds = RESOURCES[building]
    known = next(((stock, row) for stock, row in known_sites if row["site"] == site), None)
    if known is not None:
        stock, area = known
        center = area["tile"]
        kind = area.get("resource_kind")
        if kind is None:
            # Older reports identify food areas by their prefix or a scout berry label.
            kind = area["site"].partition("-")[0] if stock == "food" else stock
            if stock == "food" and kind.startswith("S") and kind[1:].isdecimal():
                kind = "berries"
        if kind not in kinds or STOCKS[kind] != stock:
            raise ActionCheckError("resource_type_mismatch", "该建筑不适用于所选资源区的类型。",
                                   stage="site_resolution", details=service_area_option(area))
        kinds = {kind}
    elif site is not None:
        area = working_area(work_areas, site)
        if area is None:
            if building == "lumber_camp":
                raise lumber_area_rejection("site_resources_unconfirmed", "本轮没有这个林区或工作区编号。",
                                            known_sites, site=site)
            raise ValueError("本轮没有该资源区、工作区或资源编号。可从当前观察重选，或先换视野回查。")
        if area.get("dropoff_building", AREA_BUILDINGS.get(site)) != building:
            raise ValueError("该建筑不适用于指定的当前工作区")
        center = area["tile"]
        if building == "mill":
            kinds = kinds | {"farm"}
        elif building == "mining_camp":
            kinds = {area.get("resource", site)}
        kinds_in_use = set(area.get("work_sources", ())) or {
            snapshot.entities[ident]["kind"] for ident in area["current_resource_ids"] if ident in snapshot.entities
        }
        kinds = (kinds & kinds_in_use) or kinds
    else:
        anchor = targets.get(anchor_id) if type(anchor_id) is int else None
        if anchor is None or anchor["kind"] not in kinds:
            raise ValueError("找空地需要该建筑对应的当前资源编号")
        center = anchor["position"][:2]
        kinds = {anchor["kind"]}
    sources = [row for row in snapshot.entities.values() if row["kind"] in kinds
               and (complete(row) if row["kind"] == "farm" else row[RESOURCE_QUANTITY[row["kind"]]] > 0)
               and dist(center, row["position"][:2]) <= WORK_AREA_TILES
               and entity_in_playfield(row, snapshot, size)]
    if not sources or (anchor_id is not None and all(row["id"] != anchor_id for row in sources)):
        if building == "lumber_camp":
            details = {}
            if site is not None:
                infer_recheck = known is None and not map_point_visible(center, snapshot, size)
                details = service_area_option(area, infer_recheck=infer_recheck)
                details.pop("build_anchor", None)
            raise lumber_area_rejection("site_resources_unconfirmed", "指定区域没有当前画面可确认的木材目标。",
                                        known_sites, site=site, anchor_id=anchor_id, details=details)
        raise ActionCheckError("site_resources_unconfirmed", "指定区域没有当前画面可确认的资源，可移镜头回查或派单位补视野。",
                               stage="site_resolution", details=service_area_option(area) if site is not None else None)
    if building == "lumber_camp":
        reported_anchor = entity_reference(known[1].get("build_anchor"), targets) if known else None
        selected = next((row for row in sources if row["id"] == (anchor_id or reported_anchor)), None)
        selected = selected or area_anchor(center, sources, targets)
        group = connected_trees(sources, selected) if selected else []
        if len(group) < MIN_LUMBER_CAMP_TREES:
            raise lumber_area_rejection(
                "woodline_unconfirmed", "所选区域目前只确认到散树，伐木场需要绑定当前可确认的连片树林。",
                known_sites, site=site, anchor_id=anchor_id, details={"source_ids": [row["id"] for row in sources]})
        sources = group
    return center, sources


def area_anchor(center, sources, targets):
    return min((row for row in sources if row["kind"] != "farm" and row["id"] in targets),
               key=lambda row: (dist(center, row["position"][:2]), row["id"]), default=None)


def resource_grounding(building, point, sources, snapshot, *, occupied=None):
    positions = [row["position"][:2] for row in sources]
    stock = "food" if building == "mill" else STOCKS[sources[0]["kind"]]
    if occupied is None:
        occupied = delivery_occupancy(snapshot)
    distances = delivery_distances(footprint_bounds(point, building), positions, occupied)
    proposed = round(median(distances), 1) if distances else None
    existing, references = existing_delivery(snapshot, stock, positions, occupied=occupied)
    existing = round(existing, 1) if existing is not None else None
    saved = round(existing - proposed, 1) if existing is not None and proposed is not None else None
    return dict(source_ids=sorted(row["id"] for row in sources), stock=stock,
                remaining_resource=sum(row[RESOURCE_QUANTITY[row["kind"]]] for row in sources)
                if all(row["kind"] != "farm" for row in sources) else None,
                # Keep the existing center-based placement preference separate from delivery distance.
                nearest_tiles=round(min(dist(point, position) for position in positions), 1),
                distance_basis=DELIVERY_DISTANCE_BASIS, median_tiles=proposed, existing_median_tiles=existing,
                median_tiles_saved=saved,
                existing_dropoffs=references)


def farm_camera_action(snapshot, point, target=None):
    if target is None or (target["kind"] != "town_center" and any(abs(value - center) > VIEW_REACH_TILES
                            for value, center in zip(point, snapshot.camera))):
        target = min(snapshot.records("town_center").values(), default=None,
                     key=lambda row: dist(point, row["position"][:2]))
    return dict(action="camera", target=target["id"]) if target is not None else None


def farm_view_error(snapshot, point, *, dropoff=None, stage=None):
    """Return a camera action that can bring the farm's intended area into view."""
    details = dict(site_point=list(point))
    message = "拟建农田区域不在当前可确认地面内。需要新视野才能重新选址。"
    if camera := farm_camera_action(snapshot, point, dropoff):
        details["camera_action"] = camera
        message += f"可用 camera 的 target={camera['target']} 回看附近，按新画面选择田位。"
    return ActionCheckError("farm_site_outside_view", message, stage=stage, details=details)


def farm_search_options(targets, snapshot, size, occupied, *, failed_dropoff=None, radius=WORK_AREA_TILES):
    """Find visible farm space, or alternatives after the chosen search failed."""
    failed_id = failed_dropoff["id"] if failed_dropoff else None
    search_radius = VIEW_REACH_TILES if failed_dropoff else radius
    options = []
    for row in finished_dropoffs(snapshot, "food"):
        ident = row["id"]
        if ident not in targets or (ident == failed_id and radius == search_radius):
            continue
        center = row["position"][:2]
        if any(dist(point, center) <= search_radius and footprint_clear(point, "farm", snapshot, size, occupied)
               for point in nearby_points(center, search_radius, 0.5)):
            options.append(dict(site=ident, search_radius=search_radius))
        elif failed_dropoff and ident != failed_id and not map_point_visible(center, snapshot, size):
            camera = farm_camera_action(snapshot, center, row)
            if camera and camera["target"] == ident:
                options.append(dict(camera_action=camera))
    return sorted(options, key=lambda option: (option.get("site") != failed_id, "site" not in option))[:3]


def farm_site_error(targets, snapshot, size, placements):
    options = []
    if snapshot.farm_available is not False and snapshot.wood >= snapshot.building_cost("farm"):
        options = farm_search_options(targets, snapshot, size, occupied_tiles(snapshot, placements))
    return ActionCheckError("farm_site_required",
                            "建农田可给 point 指定本轮地图落点，或用 site 选择已完工的城镇中心或磨坊。"
                            "farm_options 列出已找到田位的交粮点。",
                            stage="site_resolution", details={"farm_options": options})


def resolve_build_site(answer, targets, snapshot, size, work_areas, placements=(), *, samples=(), farm_failures=None,
                       resource_report=None, alternate_to=None, require_improvement=True, unbound_mill_area=None,
                       preview_limit=0):
    """Resolve the selected site and pass the resulting coordinates through the regular parser."""
    if not isinstance(answer, dict) or answer.get("action") != "build":
        return None
    building, site, anchor_id = (answer.get(key) for key in ("building", "site", "resource_id"))
    if building == "farm":
        if answer.get("point") is not None and site == "view":
            # The explicit point already limits this farm to the current view.
            site = None
        if (anchor_id is not None or (answer.get("point") is None and site is None)
                or (answer.get("point") is not None and site is not None)):
            raise farm_site_error(targets, snapshot, size, placements)
    resource_building = isinstance(building, str) and building in RESOURCES
    known_sites = [(stock, row) for stock in AREA_RESOURCES[building]
                   for row in (resource_report or {}).get(stock, {}).get("sites", ())] if resource_building else []
    purpose = answer.get("unbound_purpose")
    unbound_mill = building == "mill" and purpose == "farm_area" and site is None and anchor_id is None
    if building == "mill" and purpose is not None:
        if site is not None or anchor_id is not None:
            area = referenced_site([row for _, row in known_sites], site)
            options = [service_area_option(area, infer_recheck=False)] if area else []
            message = ("磨坊同时声明了资源绑定和独立磨坊用途。要服务已选资源区，请保留 site 或 resource_id，"
                       "删除 unbound_purpose。")
            if options:
                message += "resource_options 里有该区域和当前可用的回查信息。"
            raise ActionCheckError(
                "mill_purpose_conflict", message, stage="site_resolution",
                details=dict(selected_site=area["site"] if area else site, resource_options=options))
        if not unbound_mill or (answer.get("point") is None and unbound_mill_area is None):
            raise ActionCheckError(
                "service_area_required",
                '磨坊可用 site 或 resource_id 绑定采食区。若要先建独立磨坊，请同时给出 point 和 '
                'unbound_purpose:"farm_area"。',
                stage="site_resolution")
    if resource_building and not unbound_mill:
        if area := referenced_site([row for _, row in known_sites], site):
            site = area["site"]
        elif site is not None and anchor_id is None and working_area(work_areas, site) is None:
            ident = entity_reference(site, targets)
            if ident in targets:
                site, anchor_id = None, ident
                answer = dict(answer, site=None, resource_id=anchor_id)
        if site is None and anchor_id is None:
            if building == "lumber_camp":
                raise lumber_area_rejection("service_area_required", "伐木场须用 site 或本轮 resource_id 绑定连片树林。",
                                            known_sites)
            working_sites = [area for row in work_areas.values() for area in (row, row.get("other_area"))
                             if area and area.get("dropoff_building", AREA_BUILDINGS.get(area["site"])) == building]
            options = [service_area_option(row) for row in (*working_sites, *(row for _, row in known_sites))]
            message = ("磨坊须用 site 或本轮 resource_id 绑定采食区。"
                       '若要先建独立磨坊，可用 point 和 unbound_purpose:"farm_area"。' if building == "mill" else
                       "伐木场和采矿营地须用 site 或本轮 resource_id 绑定服务区，用作升级前置时也一样。"
                       "可保留原 point。如还没确认合适的资源区，可以回查，或选择另一种前置建筑。")
            raise ActionCheckError("service_area_required", message,
                                   stage="site_resolution", details={"resource_options": options})
        if purpose is not None:
            raise ValueError("unbound_purpose 仅用于没有指定服务区的磨坊。")
    if answer.get("point") is not None:
        if any(key in answer for key in ("search_radius", "allow_farther_resource_site", "preserve_farm_space")):
            raise ValueError("自选落点请给 point，与委托选址参数二选一")
        if site is not None and (not resource_building or anchor_id is not None):
            raise ValueError("只有资源建筑可以用 point 和 site 同时声明落点与服务区，请勿再给 resource_id。")
        decision = parse_decision(answer, targets, map_actions=True, feudal=True, site_preview=bool(preview_limit))
        sources = []
        if unbound_mill:
            decision.update(service_area_unbound=True, unbound_purpose=purpose)
        if resource_building and (site is not None or anchor_id is not None):
            center, sources = resource_area(building, site, decision["resource_id"], targets, snapshot, size,
                                            work_areas, known_sites)
            anchor = area_anchor(center, sources, targets) if site is not None else targets[decision["resource_id"]]
            if anchor is None and building != "mill":
                raise ActionCheckError("site_resources_unconfirmed", "这片资源区没有当前可用的锚点，请重新观察。")
            if anchor is not None:
                decision.update(resource_id=anchor["id"], resource=anchor["kind"])
            if site is not None:
                decision["site"] = site
            delivery_occupied = delivery_occupancy(snapshot, placements)
            decision["site_grounding"] = dict(site=site, region=list(center), explicit_point=True,
                                               **resource_grounding(building, decision["point"], sources, snapshot,
                                                                    occupied=delivery_occupied))
        if map_point_visible(decision["point"], snapshot, size):
            if conflict := build_footprint_conflict(snapshot, decision, placements if preview_limit else ()):
                explain_footprint_conflict(conflict, answer, decision, targets, snapshot, size, work_areas, placements,
                                           samples=samples, resource_report=resource_report)
                conflict.stage = "site_resolution"
                raise conflict
            if sources and (check := dropoff_conflict_check(
                    building, sources, snapshot, size, samples, delivery_occupied)):
                if duplicate := check(decision["point"]):
                    raise redundant_dropoff_error(duplicate, known_sites, stage="site_resolution")
        return [decision] if preview_limit else decision
    if site is None and anchor_id is None and not unbound_mill:
        return None
    if not isinstance(building, str) or building not in (*RESOURCES, "farm", *BASE_BUILDINGS):
        return None
    if site is not None and anchor_id is not None:
        raise ValueError("区域选址请只给 site 或 resource_id 之一")
    cost = snapshot.building_cost(building)
    if not preview_limit and snapshot.wood < cost:
        raise ValueError(f"木材未达到建造预算，需要 {cost:g}，当前 {snapshot.wood}")

    chosen_dropoff = None
    builder = None
    base_area = building in BASE_BUILDINGS or unbound_mill
    if building == "farm":
        site = entity_reference(site, targets)
        chosen_dropoff = next((row for row in finished_dropoffs(snapshot, "food")
                               if row["id"] == site and site in targets), None)
        if chosen_dropoff is None:
            raise farm_site_error(targets, snapshot, size, placements)
        center, sources = chosen_dropoff["position"][:2], []
    elif base_area:
        if unbound_mill:
            center = unbound_mill_area
        elif site == "view":
            center = snapshot.camera[:2]
        elif (isinstance(site, list) and len(site) == 2 and all(type(value) in (int, float)
              and 1 <= value <= 1000 and (value * 2) % 1 == 0 for value in site)
              and map_point_visible(site, snapshot, size)):
            center = site
        else:
            raise ValueError('住房和兵营可用 site:"view" 搜当前视野，或用当前地图坐标 site:[X,Y] 指定小范围')
        actors = answer.get("actors")
        builder = targets.get(actors[0]) if isinstance(actors, list) and len(actors) == 1 and type(actors[0]) is int else None
        if not (preview_limit and actors is None) and (not builder or builder["kind"] != "worker"):
            raise ValueError("请为住房或兵营指定一名当前列出的己方村民")
        sources = []
    else:
        if anchor_id is not None:
            anchor_id = entity_reference(anchor_id, targets)
            if anchor_id is None:
                raise ValueError("找空地需要该建筑对应的当前资源 ID 或画面标签")
        center, sources = resource_area(building, site, anchor_id, targets, snapshot, size, work_areas, known_sites)

    occupied = occupied_tiles(snapshot, placements)
    recent_obstacles = recent_resource_obstacles(snapshot, samples) if building in EXTRA_OCCUPANCY_BUILDINGS else ()
    failed_sites = {tuple(row["tile"]): row for row in placements
                    if row["building"] == building and row["state"] == "no_foundation_seen"}
    recent_failures = {tile for tile, row in failed_sites.items()
                       if snapshot.game_s - row.get("last_sent_game_s", snapshot.game_s) <= FAILED_SITE_REVIEW_GAME_S}
    source_points = [row["position"][:2] for row in sources]
    candidates = []
    offset = 0.5 if FOOTPRINT_WIDTHS[building] % 2 else 0
    radius = answer.get("search_radius", VIEW_REACH_TILES if site == "view" else WORK_AREA_TILES)
    if type(radius) is not int or not WORK_AREA_TILES <= radius <= VIEW_REACH_TILES:
        raise ValueError(f"search_radius 需为 {WORK_AREA_TILES} 到 {VIEW_REACH_TILES} 的整数格数")
    farm_key = (site, radius, frozenset(occupied)) if chosen_dropoff and farm_failures is not None else None
    if farm_key is not None and (cached := farm_failures.get(farm_key)):
        raise ActionCheckError("no_clear_site", str(cached), stage="site_resolution",
                               details=dict(cached.details, reused_search=True))
    allow_farther = answer.get("allow_farther_resource_site", False)
    if type(allow_farther) is not bool:
        raise ValueError("allow_farther_resource_site 需为布尔值")
    preserve_farm_space = answer.get("preserve_farm_space", False)
    if "preserve_farm_space" in answer and (type(preserve_farm_space) is not bool or not base_area):
        raise ValueError("preserve_farm_space 是住房和兵营委托选址的布尔偏好")
    prefer_near = not allow_farther
    rejected = Counter()
    farther_candidates = 0
    layout = base_layout(snapshot, size, occupied) if base_area else None
    footprints = placed_footprints(snapshot, placements)
    town_centers = [row for row in footprints if row["kind"] == "town_center"] if building in RESOURCES else ()
    access = access_layout(snapshot, footprints)
    delivery_occupied = access[0]
    check_dropoff = dropoff_conflict_check(building, sources, snapshot, size, samples, delivery_occupied)
    duplicate = None
    keep_food_edge = building in BASE_BUILDINGS or building in {"lumber_camp", "mining_camp"}
    food_footprints = [footprint_bounds(row["position"], row["kind"]) for row in snapshot.entities.values()
                       if (keep_food_edge and row["kind"] in FOOD_BUILDINGS)
                       or (building == "mill" and row["kind"] == "town_center")]
    original_bounds = footprint_bounds(alternate_to, building) if alternate_to is not None else None
    baseline = None
    existing_median = None
    if original_bounds is not None and require_improvement and sources:
        stock = "food" if building == "mill" else STOCKS[sources[0]["kind"]]
        existing_median, _ = existing_delivery(snapshot, stock, source_points, occupied=delivery_occupied)
        if existing_median is not None:
            existing_median = round(existing_median, 1)

    def layout_risk(point, bounds, geometry, land_use, deliveries):
        touches_food = any(footprint_relation(bounds, other)[0] < 1 for other in food_footprints)
        risk = (bool(footprint_tiles(bounds) & occupied), *passage_risk(geometry, building), touches_food,
                land_use.get("food_work_tiles", 0), land_use.get("farm_space_tiles", 0))
        if sources:
            nearest = min(dist(point, source) for source in source_points)
            return (*risk, round(nearest, 1) > MAX_EDGE_TILES,
                    bool(deliveries) and existing_median is not None and round(median(deliveries), 1) >= existing_median)
        if chosen_dropoff:
            return (*risk, farm_dropoff(point, chosen_dropoff)["gap_tiles"])
        return risk

    if original_bounds is not None and require_improvement:
        baseline = layout_risk(alternate_to, original_bounds,
                               placement_geometry(original_bounds, building, footprints, access),
                               layout_for_point(alternate_to, building, layout) if layout else {},
                               delivery_distances(original_bounds, source_points, delivery_occupied))
    for point in nearby_points(center, radius, offset):
        distance = dist(point, center)
        if site != "view" and distance > radius:
            continue
        bounds = footprint_bounds(point, building)
        if bounds == original_bounds:
            continue
        if recent_obstacles and overlaps_resource_tiles(point, building, recent_obstacles):
            rejected["recently_observed_resource_occupancy"] += 1
            continue
        if not footprint_clear(point, building, snapshot, size, occupied):
            rejected["footprint_not_clear_in_view"] += 1
            continue
        if town_centers and nearest_town_center_gap(bounds, town_centers)[0] < MIN_TOWN_CENTER_DROPOFF_GAP_TILES:
            rejected["resource_building_too_close_to_town_center"] += 1
            continue
        farther = False
        touches_food = any(footprint_relation(bounds, other)[0] < 1 for other in food_footprints)
        geometry = placement_geometry(bounds, building, footprints, access)
        space = layout_for_point(point, building, layout) if layout else {}
        congestion = passage_risk(geometry, building)
        deliveries = delivery_distances(bounds, source_points, delivery_occupied) if sources else ()
        if baseline is not None:
            compared = layout_risk(point, bounds, geometry, space, deliveries)
            if compared == baseline or any(after > before for after, before in zip(compared, baseline)):
                rejected["no_layout_improvement"] += 1
                continue
        if check_dropoff and (conflict := check_dropoff(point, deliveries)):
            rejected["redundant_resource_dropoff"] += 1
            if duplicate is None:
                duplicate = conflict
            continue
        if base_area:
            score = (space["food_work_tiles"], space["farm_space_tiles"] if preserve_farm_space else 0,
                     dist(point, builder["position"][:2]) if builder else distance, space["crowded_edge_tiles"],
                     space["farm_space_tiles"], distance)
        elif chosen_dropoff:
            score = farm_dropoff(point, chosen_dropoff)["gap_tiles"], distance
        else:
            nearest = min(dist(point, source) for source in source_points)
            farther = nearest > MAX_EDGE_TILES
            farther_candidates += farther
            score = median(deliveries) if deliveries else float("inf"), nearest, distance
        priority = (prefer_near and farther, tuple(map(floor, point)) in recent_failures, touches_food)
        candidates.append((priority, congestion, score, point))
    if not candidates:
        if duplicate is not None:
            error = redundant_dropoff_error(duplicate, known_sites, stage="site_resolution")
            error.details.update(search_radius=radius, rejected=dict(rejected))
            raise error
        if rejected["no_layout_improvement"]:
            raise ActionCheckError("no_better_site", f"搜索了同一区域 {radius} 格内的空地，未找到能改善本次复核风险的落点。",
                                   stage="site_resolution")
        if chosen_dropoff and not map_point_visible(center, snapshot, size):
            raise farm_view_error(snapshot, center, dropoff=chosen_dropoff, stage="site_resolution")
        if too_close := rejected["resource_building_too_close_to_town_center"]:
            minimum = MIN_TOWN_CENTER_DROPOFF_GAP_TILES
            raise ActionCheckError(
                "resource_building_too_close_to_town_center",
                f"在所选区域 {radius} 格内找不到可用落点。{too_close} 处空地与城镇中心的占地边缘相隔不足 {minimum} 格，"
                "资源建筑不能建得这么近。可查看同一区域更外侧的空地，或另选服务区。建造指令未发送。",
                stage="site_resolution", details=dict(search_radius=radius, rejected=dict(rejected),
                                                      town_center_spacing=dict(minimum_gap_tiles=minimum)))
        message = (f"已在所选位置周围搜索 {radius} 格，{rejected['footprint_not_clear_in_view']} 个占地"
                   "不在当前画面内或与已知物体重叠，"
                   f"{rejected['recently_observed_resource_occupancy']} 个占地有近期观察到的树木或矿物。")
        details = None
        if chosen_dropoff:
            options = farm_search_options(targets, snapshot, size, occupied, failed_dropoff=chosen_dropoff,
                                          radius=radius)
            details = dict(farm_options=options, dropoff_id=site, search_radius=radius)
            message += ("已核对其他田区，见 farm_options。请选择是否换用这些范围，或安排其他工作。"
                        if options else "当前没有确认到其他田位，可换视野后再查或安排其他可见工作。")
        else:
            message += "可扩大搜索范围、移动视野或另选区域。"
        error = ActionCheckError("no_clear_site", message, stage="site_resolution", details=details)
        if farm_key is not None:
            farm_failures[farm_key] = error
        raise error

    if sources and anchor_id is None:
        anchor = area_anchor(center, sources, targets)
        if anchor is None and building != "mill":
            raise ActionCheckError("site_resources_unconfirmed", "这片资源区没有当前可用的锚点，请重新观察。")
        anchor_id = anchor["id"] if anchor else None
    common = dict(site=site, region=list(center), candidate_count=len(candidates), search_radius=radius,
                  rejected=dict(rejected), recent_failure_candidates=sum(priority[1] for priority, *_ in candidates))
    selected = sorted(candidates)[:preview_limit] if preview_limit else [min(candidates)]
    proposals = []
    for _, _, score, point in selected:
        resolved = parse_decision(dict(answer, point=list(point), resource_id=anchor_id), targets,
                                  map_actions=True, feudal=True, site_preview=bool(preview_limit))
        grounding = dict(common)
        if prior := failed_sites.get(tuple(map(floor, point))):
            grounding["previous_attempt"] = dict(status=prior["state"], game_s=prior.get("last_sent_game_s"),
                                                 observed_obstacles=prior.get("known_obstacles", []))
        if resource_building and site is not None:
            resolved["site"] = site
        if unbound_mill:
            resolved.update(service_area_unbound=True, unbound_purpose=purpose)
        if base_area:
            grounding["preserve_farm_space"] = preserve_farm_space
            grounding["layout"] = layout_for_point(point, building, layout)
            if builder:
                grounding["layout"]["builder_tiles"] = round(score[2], 1)
        elif chosen_dropoff:
            grounding["dropoff"] = farm_dropoff(point, chosen_dropoff)
        else:
            grounding.update(resource_grounding(building, point, sources, snapshot, occupied=delivery_occupied),
                             near_edge_preference=prefer_near, farther_candidates=farther_candidates)
        resolved["site_grounding"] = grounding
        proposals.append(resolved)
    return proposals if preview_limit else proposals[0]


def same_area_build_option(request, review, targets, snapshot, size, work_areas, placements, *, samples=(),
                           resource_report=None, comparison_snapshot=None, require_improvement=True):
    """Search the chosen service area without changing the requested placement."""
    group = review.get("site_resource")
    if not group:
        return None
    delegated = {key: request[key] for key in ("action", "building", "actors", "site", "resource_id", "reassign",
                                              "allow_long_travel", "search_radius", "allow_farther_resource_site")
                 if key in request}
    try:
        alternate = resolve_build_site(delegated, targets, snapshot, size, work_areas, placements,
                                       samples=samples, resource_report=resource_report, alternate_to=review["point"],
                                       require_improvement=require_improvement)
    except ValueError as error:
        status = {"no_clear_site": "not_found", "no_better_site": "no_improvement"}.get(
            getattr(error, "reason_code", None), "unavailable")
        return dict(status=status, detail=str(error))
    source_ids = alternate["site_grounding"]["source_ids"]
    comparison = comparison_snapshot or snapshot
    if source_ids != sorted(group["source_ids"]) or any(ident not in comparison.entities for ident in source_ids):
        return dict(status="sources_changed")
    distances = resource_grounding(review["building"], alternate["point"],
                                   [comparison.entities[ident] for ident in source_ids], comparison,
                                   occupied=delivery_occupancy(comparison, placements))
    reference = {key: delegated[key] for key in ("site", "resource_id") if delegated.get(key) is not None}
    geometry = site_space(snapshot, alternate["point"], review["building"], placements)
    return dict(status="candidate", point=alternate["point"], **reference, footprint=geometry["bounds"], access=geometry,
                source_ids=source_ids, distance_basis=distances["distance_basis"], median_tiles=distances["median_tiles"],
                nearest_tiles=distances["nearest_tiles"],
                search_radius=alternate["site_grounding"]["search_radius"])


def nearby_build_option(decision, targets, snapshot, size, placements, *, samples=(), require_improvement=True):
    """Use the same search for an alternate site in the selected local area."""
    kind, point = decision["building"], decision["point"]
    grounding = decision.get("site_grounding") or {}
    request = dict(action="build", building=kind, actors=decision["actors"], reassign=decision["reassign"])
    if "search_radius" in grounding:
        request["search_radius"] = grounding["search_radius"]
    mill_area = None
    if kind == "farm":
        dropoff = grounding.get("dropoff") or decision.get("site_dropoff")
        if dropoff is None:
            dropoff = min((farm_dropoff(point, row) for row in finished_dropoffs(snapshot, "food")),
                          key=lambda row: (row["gap_tiles"], row["straight_tiles"], row["id"]), default=None)
        if not dropoff or dropoff["id"] not in targets:
            return None
        request["site"] = dropoff["id"]
    elif decision.get("service_area_unbound"):
        mill_area = grounding.get("region") or point
        request.update(site=None, unbound_purpose="farm_area")
    elif kind in BASE_BUILDINGS:
        request.update(site=grounding.get("site") or point, preserve_farm_space=True)
    else:
        return None

    try:
        alternative = resolve_build_site(request, targets, snapshot, size, {}, placements, samples=samples,
                                         alternate_to=point, require_improvement=require_improvement,
                                         unbound_mill_area=mill_area)
    except ActionCheckError as error:
        if error.reason_code == "no_better_site":
            return dict(status="no_improvement", detail=str(error))
        return None
    except ValueError:
        return None
    grounding = alternative["site_grounding"]
    geometry = site_space(snapshot, alternative["point"], kind, placements)
    return dict(status="candidate", point=alternative["point"], footprint=geometry["bounds"], access=geometry,
                **{key: grounding[key] for key in ("layout", "dropoff") if key in grounding})


def explain_footprint_conflict(error, request, decision, targets, snapshot, size, work_areas, placements, *,
                               samples=(), resource_report=None):
    """Return an alternative proposal without changing the requested point."""
    grounding = decision.get("site_grounding") or {}
    if "source_ids" in grounding:
        alternative = same_area_build_option(request, dict(decision, site_resource=grounding),
                                             targets, snapshot, size, work_areas, placements,
                                             samples=samples, resource_report=resource_report, require_improvement=False)
        if alternative["status"] != "candidate":
            return
    else:
        alternative = nearby_build_option(decision, targets, snapshot, size, placements, samples=samples,
                                          require_improvement=False)
    if alternative:
        error.details["same_area_candidate"] = {key: alternative[key] for key in ("point", "site", "resource_id", "dropoff")
                                                if key in alternative}
