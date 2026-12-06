"""Identify placements that duplicate a resource area's observed delivery route."""

from collections import defaultdict
from math import dist

from ..bridge.xs_bridge import LABELS, RESOURCES
from ..observation.game_observation import RESOURCE_QUANTITY, entity_in_playfield
from ..observation.work_area import DELIVERY_HISTORY_GAME_S, WORK_AREA_TILES
from ..trials.build_evidence import STOCKS, deposit
from .building_space import delivery_distances, finished_dropoffs, footprint_bounds


def confirmed_delivery_routes(snapshot, stock, sources, occupied, samples):
    start = snapshot.game_s - DELIVERY_HISTORY_GAME_S
    history = [sample for sample in samples if start <= sample.game_s < snapshot.game_s] + [snapshot]
    ids = {row["id"] for row in sources}
    points = [row["position"][:2] for row in sources]
    routes = []
    for dropoff in finished_dropoffs(snapshot, stock):
        distances = delivery_distances(footprint_bounds(dropoff["position"], dropoff["kind"]), points, occupied)
        if distances and (evidence := deposit(history, dropoff, stock, start, source_ids=ids, newest_first=True)):
            routes.append((dropoff, distances, evidence))
    return routes


def other_delivery_options(building, sources, snapshot, size, occupied):
    """Recognize a nearby additional group, including the other mineral for a mining camp."""
    ids = {row["id"] for row in sources}
    groups = defaultdict(list)
    for row in snapshot.entities.values():
        kind = row["kind"]
        if (row["id"] not in ids and kind in RESOURCES[building] and row[RESOURCE_QUANTITY[kind]] > 0
                and entity_in_playfield(row, snapshot, size)):
            groups[STOCKS[kind]].append(row["position"][:2])
    options = []
    for stock, points in groups.items():
        routes = [distances for row in finished_dropoffs(snapshot, stock)
                  if (distances := delivery_distances(footprint_bounds(row["position"], row["kind"]), points, occupied))]
        best = [min(distances) for distances in zip(*routes)] if routes else [float("inf")] * len(points)
        options.extend(zip(points, best))
    return options


def dropoff_conflict_check(building, sources, snapshot, size, samples, occupied):
    """Prepare a check for a bound service area with evidence of actual delivery."""
    if not sources or not samples:
        return None
    stock = STOCKS[sources[0]["kind"]]
    routes = confirmed_delivery_routes(snapshot, stock, sources, occupied, samples)
    if not routes:
        return None
    other_options = other_delivery_options(building, sources, snapshot, size, occupied)
    points = [row["position"][:2] for row in sources]

    def check(point, distances=None):
        bounds = footprint_bounds(point, building)
        proposed = delivery_distances(bounds, points, occupied) if distances is None else distances
        if not proposed:
            return None
        route = next((route for route in routes if all(a >= b for a, b in zip(proposed, route[1]))), None)
        if route is None:
            return None
        nearby = [(pos, before) for pos, before in other_options if dist(pos, point) <= WORK_AREA_TILES]
        extra = delivery_distances(bounds, [pos for pos, _ in nearby], occupied)
        if any(after < before for after, (_, before) in zip(extra, nearby)):
            return None
        dropoff, existing, evidence = route
        return dict(
            point=list(point), resource=stock, existing_dropoff=f"{LABELS[dropoff['kind']]}{dropoff['id']}",
            last_confirmed_delivery_game_s=evidence["game_s"],
            sources=[dict(id=row["id"], existing_tiles=round(before, 1), proposed_tiles=round(after, 1))
                     for row, before, after in zip(sources, existing, proposed)],
        )

    return check
