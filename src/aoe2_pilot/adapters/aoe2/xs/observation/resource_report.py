"""Report resource locations and what can be done with them this turn."""

from collections import Counter, defaultdict
from math import dist, floor

from ..actions.building_space import delivery_occupancy, finished_dropoffs, nearby_dropoffs
from ..bridge.xs_bridge import LABELS, STOCK_BY_SOURCE, idle
from .food_transition import FOOD_KINDS
from .game_observation import RESOURCE_QUANTITY, map_point_visible
from .work_area import (
    CAMERA_REACH_TILES, MIN_FOREST_TREES, MIN_LUMBER_CAMP_TREES, WORK_AREAS, WORK_AREA_TILES, connected_trees,
)


WOOD_SITE_PREFIXES = ("wood", "forest")


def without_repeated_fields(row, known):
    """Keep facts which differ from or are absent in the referenced record."""
    return {key: value for key, value in row.items() if key not in known or value != known[key]}


def referenced_site(sites, reference):
    """Resolve a current site name or a unique alias for the same resource group."""
    if not isinstance(reference, str):
        return None
    prefix, separator, suffix = reference.rpartition("-")
    source_id = int(suffix) if separator and suffix.isascii() and suffix.isdecimal() and len(suffix) <= 11 else None
    aliases = {}
    for row in sites:
        if row["site"] == reference:
            return row
        site_prefix = row["site"].rpartition("-")[0]
        same_kind = prefix == site_prefix or (prefix in WOOD_SITE_PREFIXES and site_prefix in WOOD_SITE_PREFIXES)
        same_source = same_kind and source_id in row.get("source_ids", ())
        if reference in row.get("aliases", ()) or same_source:
            aliases[row["site"]] = row
    return next(iter(aliases.values())) if len(aliases) == 1 else None


def resource_report_for_prompt(report):
    return {stock: dict(row, sites=[{key: value for key, value in site.items() if key != "source_ids"}
                                    for site in row["sites"]]) for stock, row in report.items()}


def mining_survey_feedback(view, report, commands):
    """Expose a mine check with no confirmed target and a playable scouting option."""
    sites = {site["site"]: (kind, site) for kind in ("gold", "stone") for site in report[kind]["sites"]}
    for order in reversed(commands):
        if order["action"] != "camera":
            continue
        name = (order.get("site_destination") or {}).get("site", order.get("site"))
        if name not in sites:
            continue
        kind, site = sites[name]
        if site["current_target_count"]:
            return None
        last_camera = view.last_camera or {}
        centered = (last_camera.get("sequence") == order["sequence"]
                    and site["state"] == "centered_without_confirmed_site")
        checked_at = view.snapshot.game_s if centered else site.get("last_checked_game_s")
        if checked_at is None or checked_at <= order["game_s"]:
            continue
        feedback = dict(site=name, resource=kind, state="no_current_target",
                        checked_game_s=checked_at, currently_centered=centered)
        alternatives = [other["camera_action"] for other in report[kind]["sites"]
                        if other["site"] != name and other.get("camera_action")]
        if alternatives:
            feedback["other_sites"] = alternatives
        if option := scout_site_view(view, site["tile"], commands, allow_idle_worker=True):
            feedback.update(option)
        return feedback
    return None


def scout_site_view(view, tile, commands, *, allow_idle_worker=False):
    snapshot = view.snapshot
    unit = next(iter(snapshot.records("scout").values()), None)
    if unit is None and allow_idle_worker:
        unit = min((worker for worker in snapshot.records("worker").values() if idle(worker)),
                   key=lambda worker: dist(worker["position"][:2], tile), default=None)
    if unit is None:
        return None
    x, y = (round(value * 2) / 2 for value in tile)
    adjacent = ([x + 2, y], [x - 2, y], [x, y + 2], [x, y - 2])
    position = unit["position"][:2]
    candidates = [point for point in adjacent if map_point_visible(point, snapshot, view.capture_size)
                  and min(point) >= 1 and dist(position, point) >= 1.5]
    if not candidates:
        candidates = [point for point in view.look_options.values()
                      if dist(point, tile) < min(dist(position, tile), dist(snapshot.camera[:2], tile))
                      and dist(position, point) >= 1.5]
    if not candidates:
        return None
    point = min(candidates, key=lambda point: (dist(point, tile), dist(point, position)))
    prior = next((order for order in reversed(commands)
                  if (order["action"] == "scout" and order["target"] == unit["id"])
                  or (order["action"] == "worker_move" and not order.get("queue") and unit["id"] in order["actors"])), None)
    if prior and dist(prior["point"], point) < 2 and snapshot.game_s - prior["game_s"] < 20:
        return dict(scout_state="recently_dispatched", scout_destination=prior["point"])
    return dict(scout_action=dict(action="move", actors=[unit["id"]], point=list(point)),
                scout_waypoint=point not in adjacent)


def dropoff_focus(report, work_areas, review=None):
    """Choose the resources whose current work makes drop-off knowledge useful now."""
    focus = set()
    for stock, main in work_areas.items():
        for area in (main, main.get("other_area")):
            if not area or not area.get("on_site_worker_ids", area["worker_ids"]):
                continue
            dropoff = area.get("confirmed_delivery") or area.get("nearest_dropoff")
            if dropoff is None or dropoff.get("straight_tiles") is None or dropoff["straight_tiles"] > WORK_AREA_TILES:
                focus.add(stock)
            elif (stock == "wood" and len(area["current_resource_ids"]) < MIN_FOREST_TREES
                  and any(site.get("camera_action") or site.get("build_anchor") for site in report[stock]["sites"])):
                focus.add(stock)
    reviewed = ((review or {}).get("site_resource") or {}).get("stock")
    if reviewed in report:
        focus.add(reviewed)
    return focus


def dropoff_comparisons(report, work_areas, focus, *, resources=None, research_costs=None, snapshot=None):
    """Present visible resource sites alongside current delivery and unpaid research costs."""
    resources = resources or {}
    research_costs = research_costs or {}
    comparisons = {}
    for stock in sorted(focus | work_areas.keys() | research_costs.keys() | report.keys()):
        area = work_areas.get(stock)
        sites = report[stock]["sites"]
        work = [delivery_comparison(item, sites) for item in (area, (area or {}).get("other_area")) if item]
        alternatives = []
        if area or stock in focus:
            alternatives = [dropoff_site_option(site) for site in sites if site.get("camera_action")
                            and (not area or dist(site["tile"], area["tile"]) > WORK_AREA_TILES)]
            alternatives.sort(key=lambda site: site["last_seen_sources"] or 0, reverse=True)
        comparison = {}
        if stock in research_costs:
            cost = research_costs[stock]
            available = resources.get(stock, {}).get("stock")
            shortfall = max(0, cost - available) if cost is not None and available is not None else None
            comparison["research_budget"] = dict(stock=available, cost=cost, shortfall=shortfall,
                                                 covered=None if shortfall is None else shortfall == 0)
        if work:
            comparison["current_delivery"] = work
        if snapshot is not None:
            building = WORK_AREAS[stock][1]
            cost = snapshot.building_cost(building)
            visible = [dict(site=site["site"], build_anchor=site["build_anchor"],
                            current_target_count=site["current_target_count"],
                            confirmed_remaining=site["current_remaining"],
                            nearest_dropoff=site.get("nearest_dropoff"),
                            new_dropoff=dict(building=building, wood_cost=cost,
                                             can_afford_wood=snapshot.wood >= cost))
                       for site in sites if site.get("build_anchor")]
            if visible:
                comparison["visible_sites"] = visible
        if alternatives:
            comparison["can_recheck"] = alternatives[:2]
        if comparison:
            comparisons[stock] = comparison
    return comparisons


def delivery_comparison(area, sites):
    delivery = area.get("confirmed_delivery")
    dropoff = delivery or area.get("nearest_dropoff")
    info = dict(work_site=area["site"], workers_on_site=len(area.get("on_site_worker_ids", area["worker_ids"])),
                assigned_workers=len(area["worker_ids"]), dropoff=dropoff,
                confirmed_remaining=area["current_resource_remaining"] or None,
                current_target_count=len(area["current_resource_ids"]))
    if dropoff is not None:
        info["distance_basis"] = "observed_delivery" if delivery else "nearest_estimate"
    if history := area.get("delivery_history"):
        info["delivery_history"] = history
    if alternatives := area.get("nearest_other_dropoffs"):
        info["nearest_other_dropoffs"] = alternatives
    if "dropoff_building" in area:
        info["new_dropoff"] = dict(building=area["dropoff_building"], wood_cost=area.get("dropoff_wood_cost"),
                                   can_afford_wood=area.get("can_afford_dropoff"))
    candidate = min((site for site in sites if (site.get("camera_action") or site.get("build_anchor"))
                     and dist(site["tile"], area["tile"]) <= WORK_AREA_TILES),
                    key=lambda site: dist(site["tile"], area["tile"]), default=None)
    if candidate is not None:
        info["nearby_resource_site"] = dropoff_site_option(candidate)
    return info


def dropoff_site_option(site):
    return dict(site=site["site"], last_seen_sources=site.get("known_resources", site.get("bushes_seen")),
                last_seen_remaining=site.get("last_seen_remaining"),
                last_seen_game_s=(site.get("sighting_game_s") or [site.get("last_seen_game_s")])[-1],
                **{key: site[key] for key in ("camera_action", "build_anchor", "nearest_dropoff", "toward",
                                               "scout_action", "scout_state", "scout_destination") if site.get(key)})


def dropoff_prompt_view(comparisons, report, work_areas):
    """Link a comparison to sites and work areas already described in the same prompt."""
    result = {}
    for stock, comparison in comparisons.items():
        sites = {site["site"]: site for site in report.get(stock, {}).get("sites", ())}
        main = work_areas.get(stock) or {}
        areas = {area["site"]: area for area in (main, main.get("other_area")) if area and area.get("site")}
        summary = dict(comparison)
        if "visible_sites" in comparison:
            summary["visible_sites"] = []
            for row in comparison["visible_sites"]:
                site = sites.get(row["site"], {})
                known = {key: site[key] for key in ("build_anchor", "current_target_count", "nearest_dropoff")
                         if key in site}
                if "current_remaining" in site:
                    known["confirmed_remaining"] = site["current_remaining"]
                summary["visible_sites"].append(without_repeated_fields(row, known))
        if "can_recheck" in comparison:
            keys = ("site", "last_seen_sources", "nearest_dropoff", "camera_action", "toward")
            summary["can_recheck"] = [{key: row[key] for key in keys if key in row} for row in comparison["can_recheck"]]
        if "current_delivery" in comparison:
            summary["current_delivery"] = []
            for row in comparison["current_delivery"]:
                area = areas.get(row["work_site"])
                known = delivery_comparison(area, ()) if area else {}
                for key in ("work_site", "delivery_history", "nearest_other_dropoffs"):
                    known.pop(key, None)
                if comparison.get("can_recheck"):
                    known.pop("dropoff", None)
                    known.pop("distance_basis", None)
                details = without_repeated_fields(row, known)
                if candidate := details.get("nearby_resource_site"):
                    details["nearby_resource_site"] = site_option_for_prompt(candidate, sites)
                summary["current_delivery"].append(details)
        result[stock] = summary
    return result


def site_option_for_prompt(option, sites):
    site = sites.get(option["site"])
    if site is None:
        return option
    repeated = dropoff_site_option(site)
    repeated.pop("site")
    return without_repeated_fields(option, repeated)


def nearest_site_dropoff(point, dropoffs, occupied):
    return next(iter(nearby_dropoffs(point, dropoffs, occupied)), None)


def merge_scouted_berries(sites, scout_sites, dropoffs, occupied):
    """Keep one choice per berry group, using shared game object IDs as evidence."""
    for scout in scout_sites:
        aliases = {f"berries-{ident}" for ident in scout.get("source_ids", ())}
        match = next((site for site in sites if aliases.intersection((site["site"], *site.get("aliases", ())))), None)
        fresh = (scout["state"] == "unreviewed" or (scout.get("new_sighting_after_check")
                                                    and not scout.get("currently_centered")))
        if match is not None:
            match["aliases"] = sorted(({scout["site"], *match.get("aliases", ())} | aliases) - {match["site"]})
            match.setdefault("scout_alias_tiles", {})[scout["site"]] = list(scout["tile"])
            if (fresh and match["state"] == "reviewed_no_current_target"
                    and scout["last_seen_game_s"] > match["last_checked_game_s"]
                    and (match["camera_reachable"] or match.get("toward"))):
                match.update(state="recheck", camera_action=dict(action="camera", site=match["site"]))
            continue
        if scout["state"] == "visible":
            continue
        option = {key: value for key, value in scout.items() if key != "source_ids"}
        option.update(resource_kind="berries", current_target_count=0, current_remaining=None)
        if aliases:
            option["aliases"] = sorted(aliases)
        if nearest := nearest_site_dropoff(scout["tile"], dropoffs, occupied):
            option["nearest_dropoff"] = nearest
        if fresh and (scout["camera_reachable"] or scout.get("toward")):
            option["camera_action"] = dict(action="camera", site=scout["site"])
        sites.append(option)


def resource_report(snapshot, samples, current_targets, descriptions, food, farm_targets, work_areas, camera_steps):
    other_stocks = ("wood", "gold", "stone")
    known = {kind: {} for kind in (*other_stocks, *FOOD_KINDS)}
    full_views = []
    cutoff = snapshot.game_s, snapshot.view_request
    for sample in (*samples, snapshot):
        if (sample.game_s, sample.view_request) > cutoff:
            continue
        for ident, row in sample.resource_positions.items():
            known[row["kind"]].setdefault(ident, (sample.game_s, row))
        if sample.view_scope == "compact":
            continue
        if sample.view_scope in ("full", "legacy"):
            full_views.append(sample)
        for ident, row in sample.entities.items():
            kind = row["kind"]
            if kind in known and row.get(RESOURCE_QUANTITY[kind], -1) >= 0:
                known[kind][ident] = (sample.game_s, row)
    states = Counter(row["work_state"] for row in descriptions if row["kind"] == "farm")
    occupied = delivery_occupancy(snapshot)
    food_sites = [site for kind in FOOD_KINDS
                  for site in observed_sites(snapshot, kind, known[kind], current_targets, camera_steps, full_views,
                                             occupied=occupied)
                  if kind == "berries" or site.get("camera_action")]
    if scout_sites := food["scout_berry_sites"]:
        merge_scouted_berries(food_sites, scout_sites, finished_dropoffs(snapshot, "food"), occupied)
    report = {"food": dict(**food["food_choices"], farms_open_in_view=len(farm_targets),
                           farms_in_construction=states["under_construction"], farms_occupied=states["occupied"],
                           sites=food_sites)}
    for kind in other_stocks:
        report[kind] = dict(sites=observed_sites(snapshot, kind, known[kind], current_targets, camera_steps, full_views,
                                                occupied=occupied))
    for kind, area in work_areas.items():
        remaining = area["current_resource_remaining"]
        report[kind]["current_work_area"] = dict(
            site=area["site"], workers=len(area["worker_ids"]), visible_resources=area["observed_resource_count"],
            workers_on_site=len(area.get("on_site_worker_ids", area["worker_ids"])),
            remaining=sum(remaining.values()) if remaining else None, nearest_dropoff=area.get("nearest_dropoff"))
    return report


def woodline_anchor(trees):
    trees = tuple(trees)
    return next((tree["id"] for tree in trees if len(connected_trees(trees, tree)) >= MIN_LUMBER_CAMP_TREES), None)


def observed_sites(snapshot, kind, last_seen, current_targets, camera_steps, full_views=(), *, occupied=None):
    """Use remembered objects to locate a site and fresh targets to make it actionable."""
    quantity = RESOURCE_QUANTITY[kind]
    objects = {ident: row for ident, (_, row) in last_seen.items() if quantity not in row or row[quantity] > 0}
    current = {ident for ident in objects.keys() & current_targets if ident in snapshot.entities
               and snapshot.entities[ident][quantity] > 0}
    buckets = defaultdict(list)
    points = {ident: row["position"][:2] for ident, row in objects.items()}
    for ident, (x, y) in points.items():
        buckets[floor(x / WORK_AREA_TILES), floor(y / WORK_AREA_TILES)].append(ident)
    groups = {}
    for anchor, (x, y) in points.items():
        col, row = floor(x / WORK_AREA_TILES), floor(y / WORK_AREA_TILES)
        groups[anchor] = {ident for dx in (-1, 0, 1) for dy in (-1, 0, 1)
                          for ident in buckets.get((col + dx, row + dy), ())
                          if dist(points[anchor], points[ident]) <= WORK_AREA_TILES}

    dropoffs = finished_dropoffs(snapshot, STOCK_BY_SOURCE[kind])
    if occupied is None:
        occupied = delivery_occupancy(snapshot)
    minimum = MIN_FOREST_TREES if kind == "wood" else 1
    sites, covered = [], set()
    candidates = sorted(groups, key=lambda ident: (
        -int(kind in FOOD_KINDS and bool(groups[ident] & current)),
        -len(groups[ident]), -len(groups[ident] & current), -last_seen[ident][0], ident))
    for anchor in candidates:
        group = groups[anchor]
        if len(sites) == 3:
            break
        visible = group & current
        if group & covered or (len(group) < minimum and not visible):
            continue
        covered.update(group)
        point = points[anchor]
        ranked = sorted(visible, key=lambda ident: (-len(groups[ident] & visible), dist(point, points[ident]), ident))
        anchor_id = ranked[0] if ranked else None
        prefix = kind
        if kind == "wood":
            anchor_id = woodline_anchor(snapshot.entities[ident] for ident in ranked)
            if anchor_id is not None or (group != visible and woodline_anchor(objects[ident] for ident in group) is not None):
                prefix = "forest"
        tag = f"{prefix}-{anchor}"
        reachable = all(abs(a - b) <= CAMERA_REACH_TILES for a, b in zip(point, snapshot.camera))
        can_recheck = reachable or bool(camera_steps)
        times = [last_seen[ident][0] for ident in group]
        measured = [ident for ident in group if quantity in objects[ident]]
        measured_times = [last_seen[ident][0] for ident in measured]
        site = dict(site=tag, tile=list(point), resource_kind=kind, camera_reachable=reachable,
                    source_ids=sorted(group), known_resources=len(group),
                    last_seen_remaining=(sum(objects[ident][quantity] for ident in measured)
                                         if len(measured) == len(group) else None),
                    sighting_game_s=[min(measured_times), max(measured_times)] if measured_times else [],
                    current_target_count=len(visible),
                    current_remaining=sum(snapshot.entities[ident][quantity] for ident in visible) if visible else None)
        if kind == "wood":
            site["can_bind_lumber_camp"] = anchor_id is not None
        if len(measured) < len(group):
            site["position_only_resources"] = len(group) - len(measured)
        if kind in ("gold", "stone"):
            site["historical_mine_ids"] = sorted(group)
        elif kind == "berries" and len(group) > 1:
            site["aliases"] = [f"berries-{ident}" for ident in sorted(group - {anchor})]
        if nearest := nearest_site_dropoff(point, dropoffs, occupied):
            site["nearest_dropoff"] = nearest
        if not reachable and camera_steps:
            site["toward"] = min(camera_steps, key=lambda direction: dist(point, camera_steps[direction]))
        if visible:
            site["state"] = "visible"
            if anchor_id is not None:
                site["build_anchor"] = f"{LABELS[kind]}{anchor_id}"
            if len(visible) < len(group) and can_recheck and dist(point, snapshot.camera[:2]) > 4:
                site["camera_action"] = dict(action="camera", site=tag)
        elif dist(point, snapshot.camera[:2]) <= 4:
            site["state"] = "centered_without_confirmed_site"
        else:
            checked = next((view for view in reversed(full_views)
                            if view.game_s > max(times) and dist(point, view.camera[:2]) <= 4), None)
            if checked is not None:
                site.update(state="reviewed_no_current_target", last_checked_game_s=checked.game_s)
            else:
                site["state"] = "recheck"
            if can_recheck and checked is None:
                site["camera_action"] = dict(action="camera", site=tag)
        sites.append(site)
    return sites
