"""Approximate ground footprints from already observed buildings and resources."""

from collections import Counter, defaultdict
from math import dist, floor, hypot
from statistics import median

from ..trials.build_evidence import DROP_OFFS, STOCKS, complete


FOOTPRINT_WIDTHS = {"town_center": 4, "farm": 3, "barracks": 3, "house": 2, "mill": 2,
                    "market": 4, "blacksmith": 3, "archery_range": 3, "stable": 3,
                    "lumber_camp": 2, "mining_camp": 2}
FOOD_BUILDINGS = {"town_center", "mill", "farm"}
DROP_OFF_BUILDINGS = frozenset().union(*DROP_OFFS.values())
OBSTACLE_QUANTITY = {"wood": "wood", "berries": "food", "gold": "wood", "stone": "food",
                     "livestock": "food", "hunt": "food"}
STATIONARY_RESOURCES = {"wood", "berries", "gold", "stone"}
DELIVERY_DISTANCE_BASIS = "open_dropoff_tiles"
MIN_TOWN_CENTER_DROPOFF_GAP_TILES = 3


def footprint_bounds(point, kind):
    width = FOOTPRINT_WIDTHS[kind]
    x, y = (floor(value) - width // 2 for value in point[:2])
    return [x, y, x + width, y + width]


def footprint_relation(first, second):
    dx = max(first[0] - second[2], second[0] - first[2])
    dy = max(first[1] - second[3], second[1] - first[3])
    return hypot(max(dx, 0), max(dy, 0)), dx < 0 and dy < 0


def nearest_town_center_gap(bounds, town_centers):
    """Return the edge gap and ID of the closest town center footprint."""
    return min(((footprint_relation(bounds, row["bounds"])[0], row["id"]) for row in town_centers),
               default=(float("inf"), None))


def footprint_tiles(bounds):
    left, top, right, bottom = bounds
    return {(x, y) for x in range(left, right) for y in range(top, bottom)}


def placed_footprints(snapshot, placements=()):
    """Keep pending footprints until the matching building is present in telemetry."""
    footprints = {}
    for row in snapshot.entities.values():
        kind = row["kind"]
        if kind in FOOTPRINT_WIDTHS:
            bounds = footprint_bounds(row["position"], kind)
            state = "completed" if kind == "town_center" or complete(row) else "foundation_seen"
            footprints[kind, tuple(bounds)] = dict(id=row["id"], kind=kind, bounds=bounds, state=state)
    for row in placements:
        if row["state"] == "sent_pending":
            kind = row["building"]
            bounds = footprint_bounds(row["point"], kind)
            footprints.setdefault((kind, tuple(bounds)), dict(id=None, kind=kind, bounds=bounds, state="sent_pending"))
    return list(footprints.values())


def edge_tiles(bounds):
    left, top, right, bottom = bounds
    edges = {(x, y) for x in range(left, right) for y in (top - 1, bottom)}
    edges.update((x, y) for x in (left - 1, right) for y in range(top, bottom))
    return {(x, y) for x, y in edges if x >= 1 and y >= 1}


def access_layout(snapshot, footprints):
    """Index the open edges of known footprints and stationary resources."""
    references = list(footprints)
    for row in snapshot.entities.values():
        kind = row["kind"]
        if kind in STATIONARY_RESOURCES and row[OBSTACLE_QUANTITY[kind]] > 0:
            x, y = map(floor, row["position"][:2])
            references.append(dict(id=row["id"], kind=kind, bounds=[x, y, x + 1, y + 1]))
    occupied = set()
    for row in references:
        if row["kind"] != "farm":
            occupied.update(footprint_tiles(row["bounds"]))
    open_edges = []
    by_tile = defaultdict(list)
    for index, row in enumerate(references):
        opened = edge_tiles(row["bounds"]) - occupied
        open_edges.append(len(opened))
        for tile in opened:
            by_tile[tile].append(index)
    return occupied, references, open_edges, by_tile


def placement_access(bounds, kind, layout):
    """Compare the approach tiles before and after placement using observed obstacles."""
    occupied, references, open_edges, by_tile = layout
    approach_tiles = len(edge_tiles(bounds) - occupied)
    if kind == "farm":
        return dict(approach_tiles=approach_tiles, reduced_access=[])
    removed = Counter(index for tile in footprint_tiles(bounds) for index in by_tile.get(tile, ()))
    changes = []
    for index, loss in removed.items():
        row, before = references[index], open_edges[index]
        after = before - loss
        stock = STOCKS.get(row["kind"])
        expected_contact = stock is not None and kind in DROP_OFFS[stock]
        if after == 0 or (after <= 2 and not expected_contact):
            changes.append(dict(row, open_before=before, open_after=after))
    changes.sort(key=lambda row: (row["open_after"], row["open_after"] - row["open_before"],
                                  row["id"] if row["id"] is not None else -1))
    return dict(approach_tiles=approach_tiles, reduced_access=changes)


def finished_dropoffs(snapshot, stock):
    return [row for row in snapshot.entities.values()
            if row["kind"] in DROP_OFFS[stock] and (row["kind"] == "town_center" or complete(row))]


def delivery_occupancy(snapshot, placements=()):
    return access_layout(snapshot, placed_footprints(snapshot, placements))[0]


def delivery_distances(bounds, sources, occupied):
    """Estimate each source's straight distance to the closest known open delivery tile."""
    approaches = [(x + 0.5, y + 0.5) for x, y in edge_tiles(bounds) - occupied]
    return [min(dist(point, tile) for tile in approaches) for point in sources] if approaches else []


def nearby_dropoffs(point, dropoffs, occupied):
    distances = []
    for row in dropoffs:
        bounds = footprint_bounds(row["position"], row["kind"])
        if estimate := delivery_distances(bounds, (point,), occupied):
            distances.append((estimate[0], row["id"], row["kind"]))
    return [dict(id=ident, kind=kind, straight_tiles=round(distance, 1))
            for distance, ident, kind in sorted(distances)]


def existing_delivery(snapshot, stock, sources, *, occupied=None):
    """Measure each source against the closest usable tile of a completed drop-off."""
    if occupied is None:
        occupied = delivery_occupancy(snapshot)
    routes = {}
    for row in finished_dropoffs(snapshot, stock):
        bounds = footprint_bounds(row["position"], row["kind"])
        if distances := delivery_distances(bounds, sources, occupied):
            routes[row["id"]] = (row["kind"], distances)
    if not routes:
        return None, []
    distances, counts = [], Counter()
    for index in range(len(sources)):
        distance, ident = min((route[index], ident) for ident, (_, route) in routes.items())
        distances.append(distance)
        counts[ident] += 1
    return median(distances), [dict(id=ident, kind=routes[ident][0], nearest_for_sources=count)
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


def placement_geometry(bounds, kind, footprints, access):
    neighbors = []
    for row in footprints:
        gap, overlaps = footprint_relation(bounds, row["bounds"])
        if gap <= 2.5:
            neighbors.append(dict(row, gap_tiles=round(gap, 1), overlaps=overlaps))
    neighbors.sort(key=lambda row: (not row["overlaps"], row["gap_tiles"],
                                    row["id"] if row["id"] is not None else -1))
    tight_food = any(row["kind"] in FOOD_BUILDINGS and row["gap_tiles"] < 1 and not row["overlaps"]
                     for row in neighbors)
    space = dict(bounds=bounds, neighbors=neighbors[:6], tight_food_edge=tight_food,
                 **placement_access(bounds, kind, access))
    if kind != "farm":
        gaps = [(edge, row) for row in neighbors if row["gap_tiles"] <= 1 and not row["overlaps"]
                and (edge := facing_edge(bounds, row["bounds"])) is not None]
        if len({edge for edge, _ in gaps}) > 1:
            space["passage_gaps"] = [row for _, row in gaps[:6]]
        else:
            space["passage_gaps"] = [row for _, row in gaps
                                     if row["gap_tiles"] == 0 and row["kind"] in DROP_OFF_BUILDINGS][:6]
    return space


def site_space(snapshot, point, kind, placements=()):
    footprints = placed_footprints(snapshot, placements)
    return dict(placement_geometry(footprint_bounds(point, kind), kind, footprints, access_layout(snapshot, footprints)),
                resources=footprint_obstacles(snapshot, point, kind))
