"""Report resource locations and what can be done with them this turn."""

from collections import Counter, defaultdict
from math import dist, floor

from ..actions.building_space import finished_dropoffs
from ..bridge.xs_bridge import LABELS
from .game_observation import RESOURCE_QUANTITY
from .work_area import CAMERA_REACH_TILES, MIN_FOREST_TREES, WORK_AREA_TILES


def dropoff_focus(report, work_areas, review=None):
    """Choose the resources whose current work makes drop-off knowledge useful now."""
    focus = set()
    for stock, main in work_areas.items():
        for area in (main, main.get("other_area")):
            if not area or not area["worker_ids"]:
                continue
            dropoff = area.get("confirmed_delivery") or area.get("nearest_dropoff")
            if dropoff is None or dropoff["straight_tiles"] >= WORK_AREA_TILES:
                focus.add(stock)
            elif (stock == "wood" and len(area["current_resource_ids"]) < MIN_FOREST_TREES
                  and any(site.get("camera_action") or site.get("build_anchor") for site in report[stock]["sites"])):
                focus.add(stock)
    reviewed = ((review or {}).get("site_resource") or {}).get("stock")
    if reviewed in report:
        focus.add(reviewed)
    return focus


def dropoff_comparisons(report, work_areas, focus):
    """Show a few actionable alternatives to the areas currently being worked."""
    comparisons = {}
    for stock in sorted(focus):
        area = work_areas.get(stock)
        alternatives = [site for site in report[stock]["sites"] if site.get("camera_action")
                        and (not area or dist(site["tile"], area["tile"]) > WORK_AREA_TILES)]
        if not alternatives:
            continue
        comparisons[stock] = dict(
            current_work=None if area is None else dict(
                site=area["site"], workers=len(area["worker_ids"]),
                confirmed_sources=len(area["current_resource_ids"]),
                confirmed_remaining=area["current_resource_remaining"]),
            can_recheck=[dict(site=site["site"],
                              last_seen_sources=site.get("known_resources", site.get("bushes_seen")),
                              last_seen_remaining=site.get("last_seen_remaining"),
                              last_seen_game_s=(site.get("sighting_game_s") or [site.get("last_seen_game_s")])[-1],
                              camera_action=site["camera_action"])
                         for site in alternatives[:2]],
        )
    return comparisons


def resource_report(snapshot, samples, current_targets, descriptions, food, farm_targets, work_areas, camera_steps):
    known = {kind: {} for kind in ("wood", "gold", "stone")}
    full_views = []
    for sample in (*samples, snapshot):
        if sample.game_s <= snapshot.game_s and sample.view_scope != "compact":
            if sample.view_scope in ("full", "legacy"):
                full_views.append(sample)
            for ident, row in sample.entities.items():
                if row["kind"] in known:
                    known[row["kind"]][ident] = (sample.game_s, row)
    states = Counter(row["work_state"] for row in descriptions if row["kind"] == "farm")
    food_sites = []
    for site in food["scout_berry_sites"]:
        option = dict(site)
        if (site["state"] == "unreviewed" or (site.get("new_sighting_after_check")
                                              and not site.get("currently_centered"))):
            option["camera_action"] = dict(action="camera", site=site["site"])
        food_sites.append(option)
    report = {"food": dict(**food["food_choices"], farms_open_in_view=len(farm_targets),
                           farms_in_construction=states["under_construction"], farms_occupied=states["occupied"],
                           sites=food_sites,
                           last_seen_berry_sites=food["berry_sites"])}
    for kind, last_seen in known.items():
        report[kind] = dict(sites=observed_sites(snapshot, kind, last_seen, current_targets, camera_steps, full_views))
        if kind in work_areas:
            area = work_areas[kind]
            report[kind]["current_work_area"] = dict(
                site=area["site"], workers=len(area["worker_ids"]), visible_resources=len(area["current_resource_ids"]),
                remaining=area["current_resource_remaining"].get(kind, 0), nearest_dropoff=area.get("nearest_dropoff"))
    return report


def observed_sites(snapshot, kind, last_seen, current_targets, camera_steps, full_views=()):
    """Use remembered objects to locate a site and fresh targets to make it actionable."""
    quantity = RESOURCE_QUANTITY[kind]
    objects = {ident: row for ident, (_, row) in last_seen.items() if row[quantity] > 0}
    current = objects.keys() & current_targets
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

    dropoffs = finished_dropoffs(snapshot, kind)
    minimum = MIN_FOREST_TREES if kind == "wood" else 1
    prefix = "forest" if kind == "wood" else kind
    sites, covered = [], set()
    candidates = sorted(groups, key=lambda ident: (
        -len(groups[ident]), -len(groups[ident] & current), -last_seen[ident][0], ident))
    for anchor in candidates:
        group = groups[anchor]
        if len(group) < minimum or len(sites) == 3:
            break
        if group & covered:
            continue
        covered.update(group)
        point = points[anchor]
        visible = group & current
        tag = f"{prefix}-{anchor}"
        reachable = all(abs(a - b) <= CAMERA_REACH_TILES for a, b in zip(point, snapshot.camera))
        can_recheck = reachable or bool(camera_steps)
        nearest = min(dropoffs, key=lambda row: dist(point, row["position"][:2]), default=None)
        times = [last_seen[ident][0] for ident in group]
        site = dict(site=tag, tile=list(point), camera_reachable=reachable, known_resources=len(group),
                    last_seen_remaining=sum(objects[ident][quantity] for ident in group),
                    sighting_game_s=[min(times), max(times)], current_target_count=len(visible))
        if nearest is not None:
            site["nearest_dropoff"] = dict(id=nearest["id"], kind=nearest["kind"],
                                            straight_tiles=round(dist(point, nearest["position"][:2]), 1))
        if not reachable and camera_steps:
            site["toward"] = min(camera_steps, key=lambda direction: dist(point, camera_steps[direction]))
        if len(visible) >= minimum:
            target = min(visible, key=lambda ident: (-len(groups[ident] & visible), dist(point, points[ident]), ident))
            site.update(state="visible", build_anchor=f"{LABELS[kind]}{target}")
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
