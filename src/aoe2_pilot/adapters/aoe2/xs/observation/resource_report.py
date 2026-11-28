"""Report resource locations and what can be done with them this turn."""

from collections import Counter, defaultdict
from math import dist, floor

from ..actions.building_space import finished_dropoffs
from ..bridge.xs_bridge import LABELS
from .game_observation import RESOURCE_QUANTITY
from .work_area import CAMERA_REACH_TILES, MIN_FOREST_TREES, WORK_AREA_TILES


def resource_report(snapshot, samples, current_targets, descriptions, food, farm_targets, work_areas, camera_steps):
    known = {kind: {} for kind in ("wood", "gold", "stone")}
    for sample in (*samples, snapshot):
        if sample.game_s <= snapshot.game_s and sample.view_scope != "compact":
            for ident, row in sample.entities.items():
                if row["kind"] in known:
                    known[row["kind"]][ident] = (sample.game_s, row)
    states = Counter(row["work_state"] for row in descriptions if row["kind"] == "farm")
    report = {"food": dict(**food["food_choices"], farms_open_in_view=len(farm_targets),
                           farms_in_construction=states["under_construction"], farms_occupied=states["occupied"],
                           sites=[dict(site, camera_action={"action": "camera", "site": site["site"]})
                                  for site in food["scout_berry_sites"]],
                           last_seen_berry_sites=food["berry_sites"])}
    for kind, last_seen in known.items():
        report[kind] = dict(sites=observed_sites(snapshot, kind, last_seen, current_targets, camera_steps))
        if kind in work_areas:
            area = work_areas[kind]
            report[kind]["current_work_area"] = dict(
                site=area["site"], workers=len(area["worker_ids"]), visible_resources=len(area["current_resource_ids"]),
                remaining=area["current_resource_remaining"].get(kind, 0), nearest_dropoff=area.get("nearest_dropoff"))
    return report


def observed_sites(snapshot, kind, last_seen, current_targets, camera_steps):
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
            site["state"] = "recheck"
            if can_recheck:
                site["camera_action"] = dict(action="camera", site=tag)
        sites.append(site)
    return sites
