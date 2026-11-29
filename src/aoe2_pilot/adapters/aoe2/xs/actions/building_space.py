"""Approximate ground footprints from already observed buildings and resources."""

from collections import Counter
from math import dist, floor, hypot
from statistics import median

from ..trials.build_evidence import DROP_OFFS, complete


FOOTPRINT_WIDTHS = {"town_center": 4, "farm": 3, "barracks": 3, "house": 2, "mill": 2,
                    "market": 4, "blacksmith": 3, "archery_range": 3, "stable": 3,
                    "lumber_camp": 2, "mining_camp": 2}
FOOD_BUILDINGS = {"town_center", "mill", "farm"}
DROP_OFF_BUILDINGS = frozenset().union(*DROP_OFFS.values())
OBSTACLE_QUANTITY = {"wood": "wood", "berries": "food", "gold": "wood", "stone": "food",
                     "livestock": "food", "hunt": "food"}


def footprint_bounds(point, kind):
    width = FOOTPRINT_WIDTHS[kind]
    x, y = (floor(value) - width // 2 for value in point[:2])
    return [x, y, x + width, y + width]


def footprint_relation(first, second):
    dx = max(first[0] - second[2], second[0] - first[2])
    dy = max(first[1] - second[3], second[1] - first[3])
    return hypot(max(dx, 0), max(dy, 0)), dx < 0 and dy < 0


def finished_dropoffs(snapshot, stock):
    return [row for row in snapshot.entities.values()
            if row["kind"] in DROP_OFFS[stock] and (row["kind"] == "town_center" or complete(row))]


def existing_delivery(snapshot, stock, sources):
    """Measure each source against the closest compatible, completed drop-off."""
    dropoffs = finished_dropoffs(snapshot, stock)
    if not dropoffs:
        return None, []
    distances, counts = [], Counter()
    by_id = {row["id"]: row for row in dropoffs}
    for point in sources:
        distance, ident = min((dist(point, row["position"][:2]), row["id"]) for row in dropoffs)
        distances.append(distance)
        counts[ident] += 1
    return median(distances), [dict(id=ident, kind=by_id[ident]["kind"], nearest_for_sources=count)
                               for ident, count in counts.most_common()]


def farm_dropoff(point, building):
    position = building["position"][:2]
    gap, _ = footprint_relation(footprint_bounds(point, "farm"), footprint_bounds(position, building["kind"]))
    return dict(id=building["id"], kind=building["kind"], straight_tiles=round(dist(point, position), 1),
                gap_tiles=round(gap, 1))


def footprint_obstacles(snapshot, point, kind):
    left, top, right, bottom = footprint_bounds(point, kind)
    return [dict(id=row["id"], kind=row["kind"], point=row["position"][:2])
            for row in snapshot.entities.values()
            if (row["kind"] in OBSTACLE_QUANTITY and row[OBSTACLE_QUANTITY[row["kind"]]] > 0
                and left <= row["position"][0] < right and top <= row["position"][1] < bottom)]


def facing_edge(bounds, other):
    for axis in (0, 1):
        across = 1 - axis
        if max(bounds[across], other[across]) >= min(bounds[across + 2], other[across + 2]):
            continue
        if other[axis + 2] <= bounds[axis]:
            return axis, -1
        if bounds[axis + 2] <= other[axis]:
            return axis, 1
    return None


def site_space(snapshot, point, kind):
    bounds = footprint_bounds(point, kind)
    neighbors = []
    for unit in snapshot.entities.values():
        if unit["kind"] not in FOOTPRINT_WIDTHS:
            continue
        other = footprint_bounds(unit["position"], unit["kind"])
        gap, overlaps = footprint_relation(bounds, other)
        if gap <= 2.5:
            neighbors.append(dict(id=unit["id"], kind=unit["kind"], bounds=other,
                                  gap_tiles=round(gap, 1), overlaps=overlaps))
    neighbors.sort(key=lambda row: (not row["overlaps"], row["gap_tiles"], row["id"]))
    tight_food = any(row["kind"] in FOOD_BUILDINGS and row["gap_tiles"] < 1 and not row["overlaps"]
                     for row in neighbors)
    space = dict(bounds=bounds, neighbors=neighbors[:6], resources=footprint_obstacles(snapshot, point, kind),
                 tight_food_edge=tight_food)
    if kind != "farm":
        gaps = [(edge, row) for row in neighbors if row["gap_tiles"] <= 1 and not row["overlaps"]
                and (edge := facing_edge(bounds, row["bounds"])) is not None]
        if len({edge for edge, _ in gaps}) > 1:
            space["passage_gaps"] = [row for _, row in gaps[:6]]
        else:
            space["passage_gaps"] = [row for _, row in gaps
                                     if row["gap_tiles"] == 0 and row["kind"] in DROP_OFF_BUILDINGS][:6]
    return space
