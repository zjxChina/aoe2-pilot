"""Relate workers to their current resource area and observed drop-off."""

from collections import Counter
from itertools import pairwise
from math import dist, floor

from ..actions.building_space import delivery_occupancy, finished_dropoffs, nearby_dropoffs
from ..trials.build_evidence import STOCKS, complete, iter_deposits
from ..bridge.xs_bridge import available_worker
from .game_observation import RESOURCE_QUANTITY
from .resource_ledger import carried_drops, stocks


WORK_AREA_TILES = 6
MIN_FOREST_TREES = 5
MIN_LUMBER_CAMP_TREES = 2
WORK_TARGET_MEMORY_GAME_S = 35
DELIVERY_HISTORY_GAME_S = 100
CAMERA_REACH_TILES = 17
WORK_AREAS = {"wood": ("W1", "lumber_camp"), "food": ("F1", "mill"),
              "gold": ("gold", "mining_camp"), "stone": ("stone", "mining_camp")}


def connected_trees(trees, anchor):
    """Find the visible stand containing the chosen tree, using touching map tiles."""
    by_tile = {tuple(map(floor, row["position"][:2])): row for row in trees}
    origin = tuple(map(floor, anchor["position"][:2]))
    remaining = set(by_tile) - {origin}
    group = [origin]
    for x, y in group:
        neighbors = [(x + dx, y + dy) for dx in (-1, 0, 1) for dy in (-1, 0, 1)
                     if (x + dx, y + dy) in remaining]
        group.extend(neighbors)
        remaining.difference_update(neighbors)
    return [by_tile[tile] for tile in group]


def unseen_sources(snapshot, recent, known, resource):
    """Approximate unseen work sites from our own workers loading a resource in place."""
    actors = {worker["id"]: worker["target"] for worker in snapshot.records("worker").values()
              if worker["target"] >= 0 and worker["target"] not in known and worker["target"] not in snapshot.entities
              and available_worker(worker, reassign=True)}
    estimates = {}
    if not actors:
        return estimates
    for before, after in reversed(list(pairwise(recent))):
        if not 0 < after.game_s - before.game_s <= 2:
            continue
        for actor, target in actors.items():
            if target in estimates:
                continue
            old, new = before.entities.get(actor), after.entities.get(actor)
            if (old is not None and new is not None and old["target"] == new["target"] == target
                    and old.get(resource, 0) < new.get(resource, 0)
                    and dist(old["position"][:2], new["position"][:2]) <= 0.5):
                estimates[target] = (after.game_s, dict(kind=resource, position=new["position"]))
        if len(estimates) == len(set(actors.values())):
            break
    return estimates


def reconciled_delivery_intervals(samples, resource):
    """Require the stock increase to cover all visible unloading in a sample interval."""
    intervals = set()
    for index, (before, after) in enumerate(pairwise(samples)):
        if not 0 < after.game_s - before.game_s <= 2:
            continue
        previous, current = stocks(before).get(resource), stocks(after).get(resource)
        if previous is None or current is None or current <= previous:
            continue
        unloaded = sum(amount for _, _, amount in carried_drops(before, after, resource))
        if 0 < unloaded <= current - previous:
            intervals.add(index)
    return intervals


def summarize_deliveries(events):
    """Count each worker once per sampled second, and report the observed span."""
    observed = {(event["game_s"], event["worker_id"]) for event in events}
    first, last = min(observed)[0], max(observed)[0]
    return dict(delivery_count=len(observed), worker_ids=sorted({worker for _, worker in observed}),
                first_game_s=first, last_game_s=last, observed_span_game_s=last - first)


def resource_work_area(snapshot, samples, actionable, previous=None, *, resource, camera_steps=None):
    history = [sample for sample in samples if sample.game_s < snapshot.game_s] + [snapshot]
    recent = [sample for sample in history if snapshot.game_s - sample.game_s <= DELIVERY_HISTORY_GAME_S]
    source_kinds = {kind for kind, stock in STOCKS.items() if stock == resource}
    if resource == "food":
        source_kinds.add("farm")
    sources = {ident: (sample.game_s, row) for sample in history for ident, row in sample.entities.items()
               if row["kind"] in source_kinds and (row["kind"] != "farm" or complete(row))}
    estimates = unseen_sources(snapshot, recent, sources, resource) if resource != "food" else {}
    sources.update(estimates)
    assignments = {}
    for worker in snapshot.records("worker").values():
        if not available_worker(worker, reassign=True):
            continue
        current_kind = snapshot.entities.get(worker["target"], {}).get("kind")
        if (current_kind in STOCKS or current_kind == "farm") and current_kind not in source_kinds:
            continue
        source = next((target for target in (worker["target"], worker.get("secondary_target")) if target in sources), None)
        if source is None and worker.get(resource, 0) > 0:
            for sample in reversed(recent):
                if snapshot.game_s - sample.game_s > WORK_TARGET_MEMORY_GAME_S:
                    break
                target = sample.entities.get(worker["id"], {}).get("target")
                if target in sources:
                    source = target
                    break
        if source is not None:
            assignments[worker["id"]] = source
    if not assignments:
        return None

    points = {ident: sources[ident][1]["position"][:2] for ident in sorted(set(assignments.values()))}
    groups = {ident: {other for other, position in points.items() if dist(anchor, position) <= WORK_AREA_TILES}
              for ident, anchor in points.items()}
    counts = Counter(assignments.values())
    on_site = {worker for worker, target in assignments.items()
               if dist(snapshot.entities[worker]["position"][:2], points[target]) <= WORK_AREA_TILES}
    on_site_counts = Counter(assignments[worker] for worker in on_site)
    anchor = max(groups, key=lambda ident: (sum(on_site_counts[target] for target in groups[ident]),
                                           sum(counts[target] for target in groups[ident]),
                                           len(groups[ident]), sources[ident][0]))
    dropoffs = finished_dropoffs(snapshot, resource)
    occupied = delivery_occupancy(snapshot) if dropoffs else set()
    delivery_intervals = reconciled_delivery_intervals(recent, resource) if dropoffs else set()
    site, building = WORK_AREAS[resource]
    cost = snapshot.building_cost(building)

    def describe_area(site_id, area_anchor, group):
        point = list(points[area_anchor])
        workers = {worker: sources[ident][1]["kind"] for worker, ident in assignments.items() if ident in group}
        local_workers = workers.keys() & on_site
        local_sources = {ident for ident, (_, row) in sources.items()
                         if dist(point, row["position"][:2]) <= WORK_AREA_TILES}
        nearby = sorted(dropoffs, key=lambda row: dist(point, row["position"][:2]))
        delivery_sites = []
        delivery = None
        for destination in nearby:
            confirmed = list(iter_deposits(recent, destination, resource, recent[0].game_s, worker_ids=workers,
                                           source_ids=local_sources, newest_first=True,
                                           interval_indices=delivery_intervals))
            if confirmed:
                delivery_sites.append(dict(id=destination["id"], kind=destination["kind"],
                                           **summarize_deliveries(confirmed)))
                if delivery is None or confirmed[0]["game_s"] > delivery["game_s"]:
                    delivery = confirmed[0]
        observed = local_sources & snapshot.entities.keys()
        visible = sorted(observed & actionable)
        remaining = Counter()
        for ident in sorted(observed):
            row = snapshot.entities[ident]
            quantity = RESOURCE_QUANTITY.get(row["kind"])
            if quantity is not None and row[quantity] >= 0:
                remaining[row["kind"]] += row[quantity]
        area = dict(site=site_id, resource=resource, tile=point, worker_ids=sorted(workers),
                    on_site_worker_ids=sorted(local_workers), off_site_worker_ids=sorted(workers.keys() - local_workers),
                    work_sources=dict(sorted(Counter(workers.values()).items())),
                    last_seen_game_s=max(sources[ident][0] for ident in group),
                    current_resource_ids=visible, observed_resource_count=len(observed),
                    current_resource_remaining=dict(remaining),
                    dropoff_building=building, dropoff_wood_cost=cost, can_afford_dropoff=snapshot.wood >= cost,
                    camera_reachable=all(abs(a - b) <= CAMERA_REACH_TILES for a, b in zip(point, snapshot.camera)))
        if resource in ("gold", "stone"):
            carrying = [snapshot.entities[ident] for ident in workers if snapshot.entities[ident].get(resource, 0) > 0]
            dropoff_ids = {row["id"] for row in dropoffs}
            area.update(carried_units=sum(row[resource] for row in carrying),
                        returning_worker_ids=sorted(row["id"] for row in carrying if
                                                    {row["target"], row.get("secondary_target")} & dropoff_ids))
        if area_anchor in estimates:
            area["estimated_tile"] = True
        facilities = nearby_dropoffs(point, dropoffs, occupied)
        if facilities:
            area["nearest_dropoff"] = facilities[0]
            primary = delivery["building_id"] if delivery else facilities[0]["id"]
            area["nearest_other_dropoffs"] = [row for row in facilities if row["id"] != primary][:2]
        area["delivery_history"] = dict(window_game_s=DELIVERY_HISTORY_GAME_S, by_dropoff=delivery_sites)
        if delivery is not None:
            measured = next((row["straight_tiles"] for row in facilities if row["id"] == delivery["building_id"]), None)
            area["confirmed_delivery"] = dict(id=delivery["building_id"],
                                              kind=snapshot.entities[delivery["building_id"]]["kind"],
                                              worker_id=delivery["worker_id"],
                                              game_s=delivery["game_s"],
                                              straight_tiles=measured)
        if not area["camera_reachable"] and camera_steps:
            area["toward"] = min(camera_steps, key=lambda direction: dist(point, camera_steps[direction]))
        return area

    group = groups[anchor]
    area = describe_area(site, anchor, group)
    worker_tiles = {str(worker): list(points[target]) for worker, target in assignments.items()}
    previous_tiles = (previous or {}).get("worker_tiles", {})
    area.update(assigned_count=len(assignments), outside_main_worker_ids=sorted(assignments.keys() - set(area["worker_ids"])),
                worker_tiles=worker_tiles,
                moved_workers=[dict(id=int(worker), from_tile=previous_tiles[worker], to_tile=point)
                               for worker, point in sorted(worker_tiles.items())
                               if worker in previous_tiles and dist(point, previous_tiles[worker]) > WORK_AREA_TILES])
    other_targets = points.keys() - group
    if other_targets:
        secondary = max(sorted(other_targets),
                        key=lambda ident: (sum(on_site_counts[target] for target in groups[ident] & other_targets),
                                           sum(counts[target] for target in groups[ident] & other_targets),
                                           sources[ident][0]))
        secondary_site = site[:-1] + "2" if site.endswith("1") else site + "2"
        area["other_area"] = describe_area(secondary_site, secondary, groups[secondary] & other_targets)
    if previous is not None and dist(area["tile"], previous["tile"]) > WORK_AREA_TILES:
        area["previous_tile"] = previous["tile"]
        area["last_relocation"] = dict(game_s=snapshot.game_s, from_tile=previous["tile"],
                                       from_nearest_dropoff=previous.get("nearest_dropoff"))
    elif previous and previous.get("last_relocation"):
        area["last_relocation"] = previous["last_relocation"]
    return area


def summarize_work_areas(work_areas):
    """Put the current harvesting and delivery evidence together for each known work area."""
    summary = {}
    for resource, main in work_areas.items():
        summary[resource] = []
        for area in (main, main.get("other_area")):
            if area is None:
                continue
            row = dict(site=area["site"], workers=len(area["worker_ids"]),
                       workers_on_site=len(area.get("on_site_worker_ids", area["worker_ids"])),
                       visible_sources=len(area["current_resource_ids"]),
                       nearest_dropoff=area.get("nearest_dropoff"),
                       last_confirmed_delivery=area.get("confirmed_delivery"),
                       dropoff_building=area["dropoff_building"], wood_cost=area["dropoff_wood_cost"],
                       affordable=area["can_afford_dropoff"])
            if area.get("last_relocation"):
                row["last_relocation"] = area["last_relocation"]
            summary[resource].append(row)
    return summary
